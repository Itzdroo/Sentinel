"""ML risk layer: score the wallets a case already traced.

Inputs are the structures the rule engine produced for this case - the decoded
events, the NetworkX graph and the heuristic findings. Nothing here fetches
chain data or re-derives a rule: the model's job is to rank wallets for the
investigator, and every score ships with the features that produced it.
"""

from __future__ import annotations

import math
from pathlib import Path

import networkx as nx

from app.core.addressing import codec_for_family
from app.core.chains import get_chain_config
from app.core.config import APP_DIR
from app.models.schemas import (
    AnomalyFinding,
    DecodedTransferEvent,
    ExitHop,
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

        scored: list[tuple[float, str, str, list[Driver], int | None, list[str]]] = []
        for address, profile in profiles.items():
            if address in excluded:
                continue
            hops = _hops_from(graph, node_lookup, exit_hop.address, address) if downstream_only else None
            if downstream_only and hops is None:
                continue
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

        return MlRiskAssessment(
            chain=chain,
            model_name=self.model.name,
            model_version=self.model.version,
            trained_on=self.model.trained_on,
            feature_schema_version=self.model.feature_schema_version,
            decision_threshold=self.model.decision_threshold,
            exit_hop=exit_hop,
            ranking=ranking,
            wallets_scored=len(profiles),
            note=_note(exit_hop, len(ranking), self.model, len(findings), chain),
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


def _note(exit_hop: ExitHop | None, ranked: int, model: RiskModel, findings: int, chain: str = "ethereum") -> str:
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
