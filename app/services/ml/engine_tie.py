"""ML risk layer: score the wallets a case already traced.

Inputs are the structures the rule engine produced for this case - the decoded
events, the NetworkX graph and the heuristic findings. Nothing here fetches
chain data or re-derives a rule: the model's job is to rank wallets for the
investigator, and every score ships with the features that produced it.
"""

from __future__ import annotations

import math
from collections import Counter
from pathlib import Path

import networkx as nx

from app.core.addressing import codec_for_family
from app.core.chains import get_chain_config
from app.core.config import APP_DIR
from app.models.schemas import (
    AnomalyFinding,
    DecodedTransferEvent,
    ExitHop,
    MlRecipient,
    MlRiskAssessment,
    MlRiskDriver,
    MlWalletRisk,
)
from app.services.ml.exit_hop import resolve_exit_hop
from app.services.ml.features import build_profiles
from app.services.ml.model import Driver, RiskModel


MODEL_PATH = APP_DIR / "data" / "ml" / "risk_model.json"
MAX_DRIVERS = 3
MAX_RANKED = 25
# The recipient list is shown, not read in full: a depth-1 case on a busy chain
# can have thousands of single-receipt wallets, and every one of them would
# otherwise be serialised into the response and rendered into the panel. A
# five-thousand-wallet case was a 1.2 MB response before this cap.
MAX_RECIPIENTS = 25


class MlRiskEngine:
    def __init__(self, model: RiskModel | None = None, model_path: Path | None = MODEL_PATH) -> None:
        if model is not None:
            self.model = model
        elif model_path is not None and Path(model_path).exists():
            self.model = RiskModel.load(model_path)
        else:
            self.model = None

    @property
    def available(self) -> bool:
        return self.model is not None

    def assess(
        self,
        graph: nx.DiGraph,
        events: list[DecodedTransferEvent],
        findings: list[AnomalyFinding],
        *,
        target: str,
        profile: str = "incident_response",
        history_provider=None,
        widen_limit: int = MAX_RANKED,
        exchange_addresses: frozenset[str] = frozenset(),
        protocol_addresses: frozenset[str] = frozenset(),
        narrow_block_window: int = 2,
        chain: str = "ethereum",
    ) -> MlRiskAssessment | None:
        if self.model is None:
            return None

        codec = codec_for_family(get_chain_config(chain).family)
        exit_hop = resolve_exit_hop(
            events,
            target=target,
            exchange_addresses=exchange_addresses,
            protocol_addresses=protocol_addresses,
            burn_addresses=codec.burn_addresses,
        )
        profiles = build_profiles(events, narrow_block_window=narrow_block_window)
        excluded = (
            set(exchange_addresses)
            | set(protocol_addresses)
            | {event.contract_address.lower() for event in events}
            | ({exit_hop.address.lower()} if exit_hop else set())
        )
        if profile == "incident_response":
            # The root is the victim in incident response: reported as the case
            # target, never scored as a suspect. Audit profiles review it.
            excluded.add(target.lower())

        node_lookup = _lowercase_nodes(graph)
        # Incident response walks down from the exit hop; the audit profiles
        # review the whole traced graph, so every wallet is eligible there.
        downstream_only = exit_hop is not None and profile == "incident_response"

        # Which wallets can actually appear in the ranking, with their hop
        # count. Widening costs at least one API call per wallet, so the budget
        # is spent only on these and never on a counterparty nobody will read.
        eligible: list[tuple[str, int | None]] = []
        for address in profiles:
            if address in excluded:
                continue
            hops = _hops_from(graph, node_lookup, exit_hop.address, address) if downstream_only else None
            if downstream_only and hops is None:
                continue
            eligible.append((address, hops))

        widened = 0
        # The event list each widened wallet was actually scored on, so the
        # single-receipt test below reads the merged footprint rather than
        # whether a fetch happened at all: a fetch that returns only the case's
        # own transfers leaves the wallet exactly as bare as it was.
        widened_events: dict[str, list[DecodedTransferEvent]] = {}
        window_only = False
        if history_provider is not None and eligible:
            if not history_provider.supports(chain):
                # The provider reads one chain's explorer. Scoring a wallet on a
                # different chain's history would be worse than not widening, so
                # the case keeps its own window and the note says so.
                window_only = True
            else:
                for address in _widening_targets(eligible, profiles, self.model, widen_limit):
                    extra = history_provider.history(address, chain)
                    if not extra:
                        # Unfetchable history leaves the wallet on its case
                        # window rather than dropping it from the ranking.
                        continue
                    case_events = [
                        event
                        for event in events
                        if address in (event.from_address.lower(), event.to_address.lower())
                    ]
                    # The provider returns the wallet's recent transfers, so some
                    # of them are the transfers the case window already holds. A
                    # transfer is identified by its transaction hash and log
                    # index, and an overlap is merged once: counting it twice
                    # inflates the activity features and depresses the score by
                    # however much of the wallet's history the case window covers.
                    merged = list(case_events)
                    seen = {(event.tx_hash, event.log_index) for event in merged}
                    for event in extra:
                        key = (event.tx_hash, event.log_index)
                        if key in seen:
                            continue
                        seen.add(key)
                        merged.append(event)
                    profile_after = build_profiles(
                        merged, narrow_block_window=narrow_block_window
                    ).get(address)
                    if profile_after is not None:
                        profiles[address] = profile_after
                        widened += 1
                        widened_events[address] = merged

        # A wallet whose whole footprint in this case is one receipt is listed
        # but not scored. Every such wallet has the same vector - one transfer,
        # one counterparty, one token - so every one of them lands on the same
        # score, and that score reads as reassurance: a lone receipt looks like a
        # dormant wallet to a model whose features are all counts. On a chain with
        # no history source to widen from, that is the shape of every depth-1
        # recipient, which is exactly the list an investigator reads.
        window_touch: dict[str, list[DecodedTransferEvent]] = {}
        for event in events:
            window_touch.setdefault(event.from_address.lower(), []).append(event)
            recipient_key = event.to_address.lower()
            if recipient_key != event.from_address.lower():
                window_touch.setdefault(recipient_key, []).append(event)

        recipients: list[MlRecipient] = []
        bare_receipts: set[str] = set()
        for address, hops in eligible:
            touch = widened_events.get(address) or window_touch.get(address) or []
            if len(touch) != 1:
                continue
            only = touch[0]
            if only.to_address.lower() != address or only.from_address.lower() == address:
                continue
            bare_receipts.add(address)
            recipients.append(
                MlRecipient(
                    address=profiles[address].display_address,
                    received_from=only.from_address,
                    amount=only.amount,
                    token_symbol=only.token_symbol,
                    block_number=only.block_number,
                    tx_hash=only.tx_hash,
                    hops_from_exit_hop=hops,
                )
            )
        recipients.sort(key=lambda row: (-row.amount, row.address.lower()))
        recipients_total = len(recipients)
        recipients = recipients[:MAX_RECIPIENTS]

        scored: list[tuple[float, str, str, list[Driver], int | None, list[str]]] = []
        for address, hops in eligible:
            if address in bare_receipts:
                continue
            profile = profiles[address]
            score, drivers = self.model.score(profile.features)
            scored.append((score, address, profile.display_address, drivers, hops, profile.tx_hashes))

        scored.sort(key=lambda row: (-row[0], row[1]))
        ranking = [
            MlWalletRisk(
                rank=index,
                address=display_address,
                score=score,
                band=_band(score, self.model),
                hops_from_exit_hop=hops,
                drivers=[
                    MlRiskDriver(
                        feature=driver.feature,
                        label=driver.label,
                        value=round(driver.value, 6),
                        weight=round(driver.weight, 6),
                        contribution=round(driver.contribution, 6),
                        direction="raises" if driver.raises else "lowers",
                    )
                    for driver in drivers[:MAX_DRIVERS]
                ],
                evidence_tx_hashes=tx_hashes[:5],
                explanation=_explain(drivers),
            )
            for index, (score, address, display_address, drivers, hops, tx_hashes) in enumerate(
                scored[:MAX_RANKED], start=1
            )
        ]

        # A rank is a claim that one wallet is more suspicious than the next.
        # Where the scores are identical the order is alphabetical, so the note
        # says so rather than letting the numbering imply a judgement.
        # How many wallets are actually in a tie, and in how many groups. Counting
        # the rows beyond the first of each group understates it: a pair would be
        # reported as one wallet "sharing a score with itself".
        tie_sizes = Counter(round(row[0], 6) for row in scored)
        tie_groups = sum(1 for size in tie_sizes.values() if size > 1)
        tied = sum(size for size in tie_sizes.values() if size > 1)

        # The chain caveat goes above the list rather than into the note below it:
        # it says the numbers under it mean less than they look, and a reader who
        # takes the number and skips the paragraph is the one it exists for.
        window_only_note = None
        if window_only:
            window_only_note = (
                f"Scores here use only each wallet's activity inside this case's block window. The "
                f"wider fetched history is available on Ethereum only, so a {chain} case is scored on "
                "the window the trace already holds."
            )

        return MlRiskAssessment(
            chain=chain,
            model_name=self.model.name,
            model_version=self.model.version,
            trained_on=self.model.trained_on,
            feature_schema_version=self.model.feature_schema_version,
            decision_threshold=self.model.decision_threshold,
            exit_hop=exit_hop,
            ranking=ranking,
            recipients=recipients,
            recipients_total=recipients_total,
            window_only_note=window_only_note,
            wallets_scored=len(profiles),
            note=_note(
                exit_hop,
                len(ranking),
                self.model,
                len(findings),
                widened=widened,
                chain=chain,
                recipients=len(recipients),
                recipients_total=recipients_total,
                tied=tied,
                tie_groups=tie_groups,
            ),
        )


def _lowercase_nodes(graph: nx.DiGraph) -> dict[str, str]:
    return {str(node).lower(): node for node in graph.nodes}


def _hops_from(graph: nx.DiGraph, node_lookup: dict[str, str], source: str, address: str) -> int | None:
    source_node = node_lookup.get(source.lower())
    target_node = node_lookup.get(address.lower())
    if source_node is None or target_node is None:
        return None
    try:
        edges = nx.shortest_path_length(graph, source=source_node, target=target_node)
    except (nx.NetworkXNoPath, nx.NodeNotFound):
        return None
    # The graph alternates wallet and transaction nodes, so two edges are one hop.
    return max(1, math.ceil(edges / 2))


def _widening_targets(eligible, profiles, model, limit):
    """The wallets worth spending a history fetch on.

    Every wallet that can appear in the ranking is scored on its case window
    first, and only the best ``limit`` of those are widened. That keeps the
    fetch count flat as a case grows: a 400-wallet case would otherwise make
    400 API calls inside one request. A wallet outside this pre-selection keeps
    its case-window features, so widening cannot promote it into a view it
    would not otherwise have been shown in.
    """

    if limit <= 0:
        return []
    scored = sorted(
        ((model.score(profiles[address].features)[0], address) for address, _ in eligible),
        key=lambda row: (-row[0], row[1]),
    )
    return [address for _, address in scored[:limit]]


def _band(score: float, model: RiskModel) -> str:
    if score >= model.high_band:
        return "high"
    if score >= model.medium_band:
        return "medium"
    return "low"


def _explain(drivers: list[Driver]) -> str:
    pushing = [driver for driver in drivers if driver.raises][:MAX_DRIVERS] or drivers[:MAX_DRIVERS]
    parts = [f"{driver.label} = {_format_value(driver)} ({driver.contribution:+.2f})" for driver in pushing]
    return "Ranked on: " + ", ".join(parts)


def _format_value(driver: Driver) -> str:
    if driver.feature.endswith(("_pattern", "_anomaly", "_touchpoint")):
        return "yes" if driver.value >= 0.5 else "no"
    return f"{driver.value:g}"


def _note(
    exit_hop: ExitHop | None,
    ranked: int,
    model: RiskModel,
    findings: int,
    *,
    widened: int = 0,
    chain: str = "ethereum",
    recipients: int = 0,
    recipients_total: int = 0,
    tied: int = 0,
    tie_groups: int = 0,
) -> str:
    parts: list[str] = []
    if exit_hop is None:
        parts.append(
            "No exit hop found: every transfer out of the traced wallet landed on an exchange, "
            "a token contract or a known protocol. The ranking covers the whole case instead."
        )
    else:
        parts.append(
            f"{ranked} wallet(s) ranked downstream of the exit hop. Scores use only the transfer "
            "behaviour of each wallet, and every entry lists the features that drove it."
        )
    if widened:
        parts.append(
            f"{widened} of the ranked wallet(s) were scored on their wider fetched history rather "
            "than on this case's block window."
        )
    if recipients:
        shown = "" if recipients_total <= recipients else f" (the {recipients} largest of {recipients_total})"
        parts.append(
            f"{recipients_total} wallet(s) received a transfer in this window and did nothing else{shown}, so "
            "they are listed as recipients without a score. A single receipt carries no behaviour "
            "to judge: every wallet in that shape has the same features, and scoring it would put "
            "the same low number on all of them."
        )
    if tied:
        groups = "one group" if tie_groups == 1 else f"{tie_groups} groups"
        parts.append(
            f"{tied} wallet(s), in {groups}, share an identical score, so the order among them is "
            "alphabetical and not a ranking."
        )
    if findings:
        parts.append(f"{findings} rule finding(s) on this case are reported separately from the score.")
    if chain != "ethereum":
        parts.append(
            f"The model was fitted on Ethereum wallet behaviour, so on {chain.upper()} these scores order "
            "the triage rather than calibrating a probability; the features behind each score are the same "
            "on both chains and are read the same way."
        )
    if model.caveat:
        parts.append(model.caveat)
    return " ".join(parts)
