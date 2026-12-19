"""ML risk layer: score the wallets a case already traced.

Inputs are the structures the rule engine produced for this case - the decoded
events, the NetworkX graph and the heuristic findings. Nothing here fetches
chain data or re-derives a rule: the model's job is to rank wallets for the
investigator, and every score ships with the features that produced it.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from pathlib import Path

import networkx as nx

from app.core.config import APP_DIR
from app.models.schemas import (
    AnomalyFinding,
    DecodedTransferEvent,
    ExitHop,
    MlFlowShare,
    MlRiskAssessment,
    MlRiskDriver,
    MlWalletRisk,
)
from app.services.ml.exit_hop import resolve_exit_hop
from app.services.plain_text import amount as fmt_amount
from app.services.plain_text import at_block, count as fmt_count
from app.services.ml.features import build_profiles
from app.services.ml.model import Driver, RiskModel


MODEL_PATH = APP_DIR / "data" / "ml" / "risk_model.json"
MAX_DRIVERS = 3
MAX_FLOW_TOKENS = 3
MAX_RANKED = 25
MAX_DISCOVERY_RANKED = 25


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
        discovery=None,
        exchange_addresses: frozenset[str] = frozenset(),
        protocol_addresses: frozenset[str] = frozenset(),
        narrow_block_window: int = 2,
    ) -> MlRiskAssessment | None:
        if self.model is None:
            return None

        exit_hop = resolve_exit_hop(
            events,
            target=target,
            exchange_addresses=exchange_addresses,
            protocol_addresses=protocol_addresses,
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
        traced_events = list(events)
        trail = None
        if discovery is not None:
            # Discovery adds wallets to the ranking; it never rewrites the trace the
            # investigator ran, so the case's own evidence stays exactly as traced.
            trail = discovery.expand(events, target, exchange_addresses=exchange_addresses)
            if trail.events:
                events = events + trail.events
                graph = _with_discovered_edges(graph, trail.events)
                profiles = build_profiles(events, narrow_block_window=narrow_block_window)
        if history_provider is not None:
            # Widen only the wallets that can appear in the ranking: each page of
            # history is an API call, and a counterparty nobody will ever read is
            # not worth one. A wallet whose history cannot be fetched keeps its
            # case-window features rather than being dropped or scored on nothing.
            widened = {}
            for address in profiles:
                if address in excluded:
                    continue
                extra = history_provider.history(address)
                if not extra:
                    continue
                case_events = [
                    event
                    for event in events
                    if address in (event.from_address.lower(), event.to_address.lower())
                ]
                # The provider returns the wallet's recent transfers, so some of
                # them are the transfers the case window already holds. A transfer
                # is identified by its transaction hash and log index, and an
                # overlap is merged once: counting it twice inflates the activity
                # features and depresses the score by an amount that depends on how
                # much of the wallet's history the case window happens to cover.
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
                    widened[address] = profile_after
            profiles.update(widened)

        node_lookup = _lowercase_nodes(graph)
        # Incident response walks down from the exit hop; the audit profiles
        # review the whole traced graph, so every wallet is eligible there.
        downstream_only = exit_hop is not None and profile == "incident_response"

        scored: list[tuple[float, str, list[Driver], int | None, list[str]]] = []
        for address, profile in profiles.items():
            if address in excluded:
                continue
            hops = _hops_from(graph, node_lookup, exit_hop.address, address) if downstream_only else None
            if downstream_only and hops is None:
                continue
            score, drivers = self.model.score(profile.features)
            scored.append((score, address, drivers, hops, profile.tx_hashes))

        scored.sort(key=lambda row: (-row[0], row[1]))
        traced_rows = [
            row
            for row in scored
            if not (trail is not None and row[1] in trail.flow_share)
        ]
        discovered_rows = sorted(
            (row for row in scored if trail is not None and row[1] in trail.flow_share),
            key=lambda row: (-(trail.flow_weight.get(row[1], 0.0)), -row[0], row[1]),
        )
        ranking = [
            MlWalletRisk(
                rank=index,
                address=address,
                score=score,
                band=_band(score, self.model),
                hops_from_exit_hop=hops,
                discovered=trail is not None and address in trail.flow_share,
                flow_share=(
                    round(trail.flow_share[address], 6)
                    if trail is not None and address in trail.flow_share
                    else None
                ),
                flow_token=(
                    trail.flow_token.get(address) if trail is not None else None
                ),
                flow_by_token=[
                    MlFlowShare(
                        token=trail.token_symbols.get(contract, "UNKNOWN"),
                        token_address=contract,
                        share=round(share, 6),
                    )
                    for contract, share in sorted(
                        (trail.flow_by_token.get(address, {}) if trail is not None else {}).items(),
                        key=lambda item: -item[1],
                    )[:MAX_FLOW_TOKENS]
                ],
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
            for index, (score, address, drivers, hops, tx_hashes) in enumerate(
                traced_rows[:MAX_RANKED], start=1
            )
        ]
        discovery_ranking = [
            MlWalletRisk(
                rank=index,
                address=address,
                score=score,
                band=_band(score, self.model),
                hops_from_exit_hop=hops,
                discovered=True,
                flow_share=round(trail.flow_share.get(address, 0.0), 6),
                flow_token=trail.flow_token.get(address),
                flow_weight=round(trail.flow_weight.get(address, 0.0), 6),
                flow_by_token=[
                    MlFlowShare(
                        token=trail.token_symbols.get(contract, "UNKNOWN"),
                        token_address=contract,
                        share=round(share, 6),
                    )
                    for contract, share in sorted(
                        trail.flow_by_token.get(address, {}).items(),
                        key=lambda item: (
                            -item[1],
                            -trail.case_weights.get(item[0], 0.0),
                            item[0],
                        ),
                    )[:MAX_FLOW_TOKENS]
                ],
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
            for index, (score, address, drivers, hops, tx_hashes) in enumerate(
                discovered_rows[:MAX_DISCOVERY_RANKED], start=1
            )
        ]

        return MlRiskAssessment(
            model_name=self.model.name,
            model_version=self.model.version,
            trained_on=self.model.trained_on,
            feature_schema_version=self.model.feature_schema_version,
            decision_threshold=self.model.decision_threshold,
            exit_hop=exit_hop,
            ranking=ranking,
            discovery_ranking=discovery_ranking,
            wallets_scored=len(traced_rows),
            discovered_wallets=len(trail.flow_share) if trail is not None else 0,
            discovery_note=(
                trail.note(ranked=len(discovery_ranking)) if trail is not None else None
            ),
            plain_summary=_plain_summary(
                exit_hop=exit_hop,
                traced_events=traced_events,
                trail=trail,
                discovery_ranking=discovery_ranking,
                budget=discovery.budget if discovery is not None else None,
            ),
            note=_note(exit_hop, len(ranking), self.model, len(findings)),
        )


def _with_discovered_edges(graph: nx.DiGraph, events: list[DecodedTransferEvent]) -> nx.DiGraph:
    """A copy of the case graph with the discovered transfers added.

    Hop distance is resolved on this copy, so a discovered wallet is ranked at the
    depth discovery actually reached it from.
    """

    merged = graph.copy()
    for event in events:
        merged.add_edge(
            event.from_address,
            event.to_address,
            weight=event.amount,
            token=event.token_symbol,
            asset_standard=event.asset_standard,
            event_type=event.event_type,
            token_id=event.token_id,
            timestamp=event.block_timestamp,
            tx_hash=event.tx_hash,
            tx_hashes=[event.tx_hash],
            transfer_count=1,
            transfers=[event.model_dump()],
        )
        for node in (event.from_address, event.to_address):
            if node not in merged:
                merged.add_node(node, label=node, total_in=0.0, total_out=0.0)
    return merged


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


def _short(address: str) -> str:
    return address if len(address) <= 12 else f"{address[:6]}...{address[-4:]}"


def _event_when(events: list[DecodedTransferEvent], tx_hash: str) -> str | None:
    for event in events:
        if event.tx_hash == tx_hash and event.block_timestamp:
            moment = datetime.fromtimestamp(event.block_timestamp, tz=timezone.utc)
            return moment.strftime("%d %b %Y at %H:%M UTC")
    return None


def _block_span(events: list[DecodedTransferEvent]) -> tuple[int, int] | None:
    blocks = [event.block_number for event in events]
    return (min(blocks), max(blocks)) if blocks else None


def _plain_summary(
    *,
    exit_hop: ExitHop | None,
    traced_events: list[DecodedTransferEvent],
    trail,
    discovery_ranking: list,
    budget,
) -> str:
    """Three or four sentences for a reader who knows AML but not traces.

    Composed from the assessment's own facts, one clause at a time, so nothing here
    can say more than the data does. No hedge words: where something is unknown it is
    stated as unknown, and where the trace is partial it says so in the same sentence.

    Dates lead and block numbers follow in brackets, because a date is what a reader
    can place and a block is what an auditor can check.
    """

    sentences: list[str] = []

    if exit_hop is None:
        sentences.append(
            "No funds left the traced wallet inside this window: every outgoing transfer "
            "landed on an exchange, a token contract or a known protocol."
        )
    else:
        stamp = next(
            (
                event.block_timestamp
                for event in traced_events
                if event.tx_hash == exit_hop.tx_hash and event.block_timestamp
            ),
            None,
        )
        sentences.append(
            f"Funds first left the traced wallet {at_block(exit_hop.block_number, stamp)}: "
            f"{fmt_amount(exit_hop.amount)} {exit_hop.token_symbol} to {_short(exit_hop.address)}."
        )

    if discovery_ranking:
        top = discovery_ranking[0]
        token = top.flow_token or "the traced token"
        sentences.append(
            f"From there the money moved through {fmt_count(len(discovery_ranking), 'further wallet')} "
            f"we found by following the transfers; the largest carried {top.flow_share:.0%} of the "
            f"{token} flow it received and sits at {_short(top.address)}."
        )
    elif trail is not None and trail.visited:
        sentences.append(
            f"Discovery followed {fmt_count(len(trail.visited), 'wallet')} beyond the traced one and none "
            "of them carried a further share of the flow we could rank."
        )

    if trail is not None:
        counts: dict[str, int] = {}
        for _, reason in trail.cold:
            counts[reason] = counts.get(reason, 0) + 1
        stops: list[str] = []
        if counts.get("held_position"):
            held = counts["held_position"]
            stops.append(
                f"{fmt_count(held, 'wallet')} still holding what {'it' if held == 1 else 'they'} received"
            )
        if counts.get("known_exchange"):
            stops.append(f"{fmt_count(counts['known_exchange'], 'wallet')} that reached a known exchange")
        if counts.get("below_threshold"):
            stops.append(f"{fmt_count(counts['below_threshold'], 'wallet')} below the value threshold")
        if counts.get("past_depth") and budget is not None:
            stops.append(f"{fmt_count(counts['past_depth'], 'wallet')} beyond the {budget.depth}-hop limit")
        if counts.get("past_wallet_budget") and budget is not None:
            stops.append(
                f"{fmt_count(counts['past_wallet_budget'], 'wallet')} beyond the "
                f"{budget.wallets}-wallet limit"
            )
        if stops:
            sentences.append("The trail goes cold here: " + "; ".join(stops) + ".")

    limits: list[str] = []
    span = _block_span(traced_events)
    if span is not None:
        low, high = span
        where = (
            f"at block {low:,}" if low == high else f"between blocks {low:,} and {high:,}"
        )
        limits.append(
            f"The case itself traced {fmt_count(len(traced_events), 'transfer')} {where}, so anything "
            "outside that range is not in it"
        )
    if trail is not None and trail.events:
        reach = _block_span(trail.events)
        if reach is not None:
            limits.append(
                f"discovery read each wallet it followed back through its own history, as far as "
                f"block {reach[0]:,}"
            )

    tokens: dict[str, set[str]] = {}
    if trail is not None:
        for contract, symbol in trail.token_symbols.items():
            tokens.setdefault(symbol, set()).add(contract)
    for event in traced_events:
        tokens.setdefault(event.token_symbol, set()).add(event.contract_address.lower())
    shared = {symbol: contracts for symbol, contracts in tokens.items() if len(contracts) > 1}
    if shared:
        symbol, contracts = sorted(shared.items(), key=lambda item: (-len(item[1]), item[0]))[0]
        limits.append(
            f"{symbol} is used by {fmt_count(len(contracts), 'different token contract')} here, so read "
            "the contract address rather than the ticker"
        )
    if limits:
        sentences.append("; ".join(limits) + ".")

    return " ".join(sentences)


def _note(exit_hop: ExitHop | None, ranked: int, model: RiskModel, findings: int) -> str:
    parts: list[str] = []
    if exit_hop is None:
        parts.append(
            "No exit hop found: every transfer out of the traced wallet landed on an exchange, "
            "a token contract or a known protocol. The ranking covers the whole case instead."
        )
    else:
        parts.append(
            f"{fmt_count(ranked, 'wallet')} ranked downstream of the exit hop. Scores use only the transfer "
            "behaviour of each wallet, and every entry lists the features that drove it."
        )
    if findings:
        parts.append(
            f"{fmt_count(findings, 'rule finding')} on this case are reported separately from the score."
        )
    if model.caveat:
        parts.append(model.caveat)
    return " ".join(parts)
