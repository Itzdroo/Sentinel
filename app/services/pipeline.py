from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime, timedelta, timezone

from app.core.chains import get_chain_config, resolve_rpc_url, window_blocks_for
from app.core.config import APP_DIR, Settings
from app.core.exceptions import AnalyzerError, DecodeError
from app.models.schemas import AnalysisMetadata, AnalyzeRequest, DecodedTransferEvent, SankeyPayload
import os
from pathlib import Path
from typing import Any

from app.services.cases import CaseStore
from app.services.complaint import ExchangeRegistry
from app.services.conservation import build_conservation, dominant_token, wallet_flows, wallets_needing_opening_balance
from app.services.attribution import DEFAULT_DUST_THRESHOLD, build_trail
from app.services.coverage import build_coverage
from app.services.watchlist import WatchlistStore
from app.services.decoder import TransferDecoder
from app.services.etherscan import EtherscanClient
from app.services.feature_store import FeatureStore
from app.services.graph_builder import GraphConstructionFactory
from app.services.heuristics import ForensicsHeuristicsEngine
from app.services.ml import MlRiskEngine
from app.services.wallet_history import HistoryBudget, WalletHistoryCache, WalletHistoryProvider
from app.services.ingestion import IngestionEngine
from app.services.persistence import AnalysisCache, provider_fingerprint
from app.services.reporting import UseCaseReportBuilder
from app.services.serializer import D3PayloadSerializer
from app.services.tron_client import TronClient, credits_spent, reset_credits_spent
from app.services.web3_client import EthereumClient


logger = logging.getLogger(__name__)


class FlowAnalyzer:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.cache = AnalysisCache(settings.persistence_path, ttl_seconds=settings.cache_ttl_seconds)
        self.cases = CaseStore(settings.persistence_path)
        self.watchlist = WatchlistStore(settings.persistence_path)
        self.exchange_registry = ExchangeRegistry(
            Path(os.getenv("EXCHANGE_REGISTRY_PATH", str(APP_DIR / "data" / "exchanges.json")))
        )
        self.ingestion = IngestionEngine()
        self.decoder = TransferDecoder()
        self.graph_factory = GraphConstructionFactory()
        self.heuristics = ForensicsHeuristicsEngine()
        self.feature_store = FeatureStore(self.heuristics)
        self.ml_risk = MlRiskEngine()
        self.wallet_history = WalletHistoryProvider(
            WalletHistoryCache(APP_DIR.parent / "data" / "wallet_history.sqlite3"),
            budget=HistoryBudget(pages=self.settings.ml_history_pages),
            # Alchemy only when the deployment asks for it: the RPC URL is the
            # key it already holds, and a non-Alchemy node cannot serve history.
            alchemy_rpc_url=(
                self.settings.ethereum_rpc_url if self.settings.ml_history_provider == "alchemy" else None
            ),
            alchemy_pages=self.settings.ml_history_alchemy_pages,
        )
        self.report_builder = UseCaseReportBuilder()
        self.serializer = D3PayloadSerializer()
        self._clients: dict[str, Any] = {}
        self._etherscan_clients: dict[str, EtherscanClient] = {}
        self._provider_fingerprints: dict[str, str] = {}

    def client_for(self, chain: str) -> Any:
        """One trace client per chain, chosen by chain family.

        Both clients expose the same surface - block range, transfer logs,
        block timestamps, token metadata, an address codec - so ingestion and
        everything after it is written once.
        """

        if chain not in self._clients:
            config = get_chain_config(chain)
            rpc_url = resolve_rpc_url(chain)
            if config.family == "tron":
                self._clients[chain] = TronClient(self.settings, api_url=rpc_url)
            else:
                self._clients[chain] = EthereumClient(self.settings, rpc_url=rpc_url)
            self._provider_fingerprints[chain] = provider_fingerprint(f"{chain}:{rpc_url}")
        return self._clients[chain]

    def etherscan_for(self, chain: str) -> EtherscanClient:
        if chain not in self._etherscan_clients:
            config = get_chain_config(chain)
            self._etherscan_clients[chain] = EtherscanClient(
                api_key=self.settings.etherscan_api_key,
                base_url=config.explorer_api_url,
                calls_per_second=self.settings.etherscan_calls_per_second,
            )
        return self._etherscan_clients[chain]

    def provider_fingerprint_for(self, chain: str) -> str:
        self.client_for(chain)
        return self._provider_fingerprints[chain]

    def analyze(self, request: AnalyzeRequest) -> SankeyPayload:
        client = self.client_for(request.chain)
        fingerprint = self.provider_fingerprint_for(request.chain)
        if self.settings.cache_enabled and request.use_cache:
            cached = self.cache.get(request, provider_fingerprint=fingerprint)
            if cached is not None:
                return cached

        client.ensure_connected()
        if get_chain_config(request.chain).family == "tron":
            reset_credits_spent()

        ingestion_result = self.ingestion.fetch(request, client)
        decoded_events: list[DecodedTransferEvent] = []
        warnings = list(ingestion_result.warnings)
        if not ingestion_result.raw_logs and get_chain_config(request.chain).family == "tron":
            warnings.append(
                "No TRC-20 transfers involving this address in the block window. TRON traces start from a "
                "wallet address; a token contract as the root has no transfers of its own to follow."
            )

        for raw_log in ingestion_result.raw_logs:
            try:
                block_timestamp = client.get_block_timestamp(int(raw_log["blockNumber"]))
                token_metadata = client.get_token_metadata(raw_log["address"])
                explicit_abi = self._safe_contract_abi(request.chain, raw_log["address"], warnings)
                decoded_event = self.decoder.decode(
                    raw_log,
                    token_metadata=token_metadata,
                    block_timestamp=block_timestamp,
                    explicit_abi=explicit_abi,
                    codec=client.address_codec,
                )
                if self._within_timeline(request, decoded_event.block_timestamp):
                    decoded_events.append(decoded_event)
            except DecodeError as exc:
                if len(warnings) < 25:
                    warnings.append(f"decode skipped at log {raw_log.get('transactionHash')}:{raw_log.get('logIndex')}: {exc.message}")

        graph = self.graph_factory.build(decoded_events, max_depth=request.max_depth)
        coverage = build_coverage(ingestion_result, decoded_events, root=request.target)
        # The window is a duration; the detectors compare block numbers. This is
        # the one place the conversion happens, so every rule and every feature
        # sees the same window on the same chain.
        window_blocks, window_capped = window_blocks_for(request.chain, request.narrow_window_seconds)
        if window_capped:
            warnings.append(
                f"The {request.narrow_window_seconds:g}s window is {window_blocks} blocks on "
                f"{request.chain}, which is the cap; a wider window would not be searched."
            )
        partial_wallets = frozenset(
            str(item.address).lower() for item in coverage.truncated if getattr(item, "address", None)
        )
        conservation = self._conservation(client, ingestion_result, decoded_events, request)
        trail = build_trail(
            decoded_events,
            root=client.normalize_address(request.target) if request.target_type == "address" else request.target,
            max_hops=max(1, min(request.max_depth, 4)),
            dust_threshold=DEFAULT_DUST_THRESHOLD,
            token_symbol=dominant_token(decoded_events),
        )
        warnings.extend(_coverage_warnings(coverage, conservation))
        feature_result = self.feature_store.analyze(
            graph,
            decoded_events,
            narrow_block_window=window_blocks,
            thresholds=request.thresholds,
            partial_wallets=partial_wallets,
            root=(
                client.normalize_address(request.target)
                if request.target_type == "address"
                else request.target
            ),
        )
        anomalies = feature_result.findings
        finding_counts = Counter(f"{finding.type}:{finding.severity}" for finding in anomalies)
        if anomalies:
            logger.info(
                "forensic_findings_generated",
                extra={
                    "finding_total": len(anomalies),
                    "finding_counts": dict(finding_counts),
                    "feature_schema_version": feature_result.schema_version,
                },
            )
        report = self.report_builder.build(
            graph,
            decoded_events,
            anomalies,
            profile=request.analysis_profile,
            root_target=request.target,
            partial_wallets=partial_wallets,
        )
        metadata = AnalysisMetadata(
            chain=request.chain,
            target=request.target,
            target_type=request.target_type,
            analysis_profile=request.analysis_profile,
            from_block=request.from_block,
            to_block=request.to_block,
            max_depth=min(request.max_depth, 4),
            raw_log_count=len(ingestion_result.raw_logs),
            decoded_event_count=len(decoded_events),
            graph_node_count=graph.number_of_nodes(),
            graph_link_count=graph.number_of_edges(),
            full_graph_node_count=graph.number_of_nodes(),
            full_graph_link_count=graph.number_of_edges(),
            cache_status="miss" if self.settings.cache_enabled and request.use_cache else "disabled",
            timeline_start_at=request.incident_started_at,
            timeline_end_at=request.complaint_received_at,
            feature_schema_version=feature_result.schema_version,
            feature_count=len(feature_result.wallet_features),
            warnings=warnings,
            coverage=coverage,
        )
        payload = self.serializer.serialize(graph, anomalies=anomalies, report=report, metadata=metadata)
        payload.coverage = coverage
        payload.conservation = conservation
        payload.trail = trail
        payload.wallet_features = feature_result.wallet_features
        payload.rule_outcomes = feature_result.rule_outcomes
        payload.ml_risk = self.ml_risk.assess(
            graph,
            decoded_events,
            anomalies,
            target=request.target,
            profile=request.analysis_profile,
            exchange_addresses=self.exchange_registry.addresses(request.chain),
            protocol_addresses={
                role.address
                for role in report.protocol_roles
                if role.role in {"swap_router_candidate", "liquidity_pool_candidate"}
            },
            narrow_block_window=window_blocks,
            chain=request.chain,
            history_provider=self.wallet_history,
            widen_limit=self.settings.ml_history_wallets,
        )
        if payload.ml_risk and payload.ml_risk.exit_hop:
            hop = payload.ml_risk.exit_hop
            report.highlights.insert(
                0,
                f"Funds first left the traced wallet to {hop.address} at block {hop.block_number} "
                f"({hop.amount:g} {hop.token_symbol}); the ranking below starts from that hop.",
            )
        if self.settings.cache_enabled and request.use_cache:
            self.cache.set(request, payload, provider_fingerprint=fingerprint)
        if get_chain_config(request.chain).family == "tron":
            logger.info(
                "tron_credits_spent",
                extra={"chain": request.chain, "credits": credits_spent()},
            )
        return payload

    def _conservation(
        self,
        client: Any,
        ingestion_result: Any,
        decoded_events: list[DecodedTransferEvent],
        request: AnalyzeRequest,
    ) -> Any:
        """Per-wallet conservation, with opening balances where they were asked for.

        The derivation is opt-in: it costs a page-through per wallet on TRON and
        no rule, score or page element reads the result, so by default the
        report says the opening balance is not available. When it is enabled,
        only wallets whose visible outflow runs past their visible inflow get a
        lookup, so a wide trace does not turn into one API call per wallet.
        """

        flows = wallet_flows(decoded_events)
        needing = wallets_needing_opening_balance(flows)
        limit = int(getattr(self.settings, "tron_balance_lookup_limit", 0))
        enabled = bool(getattr(self.settings, "balance_lookup_enabled", False))
        balances: dict[str, Any] = {}
        family = get_chain_config(request.chain).family
        contract = _dominant_contract(decoded_events)
        if needing and enabled and family == "tron" and contract is not None and limit > 0:
            for address in needing[:limit]:
                try:
                    point = client.balance_at_block(address, contract, ingestion_result.from_block)
                except AnalyzerError as exc:
                    logger.info("balance_lookup_failed", extra={"address": address, "error": exc.message})
                    continue
                except Exception as exc:  # a balance read must never break a trace
                    logger.info("balance_lookup_failed", extra={"address": address, "error": str(exc)})
                    continue
                if point is not None:
                    balances[address] = point
        truncated = {getattr(item, "address", "") for item in ingestion_result.truncations}
        return build_conservation(
            decoded_events,
            balances=balances,
            window_start_block=ingestion_result.from_block,
            window_end_block=ingestion_result.to_block,
            window_ends_at_head=ingestion_result.to_block_is_head,
            balance_lookup_limit=limit if family == "tron" else 0,
            incomplete_wallets=truncated,
        )

    def _safe_contract_abi(self, chain: str, contract_address: str, warnings: list[str]) -> list[dict] | None:
        if get_chain_config(chain).family != "evm":
            # TRC-20 has no verified-source lookup in this app, and the Transfer
            # signature is enough to decode USDT, so there is nothing to fetch.
            return None
        try:
            return self.etherscan_for(chain).get_contract_abi(contract_address)
        except AnalyzerError as exc:
            warning = f"ABI lookup skipped for {contract_address}: {exc.message}"
            if warning not in warnings and len(warnings) < 25:
                warnings.append(warning)
            return None

    @staticmethod
    def _within_timeline(request: AnalyzeRequest, block_timestamp: int) -> bool:
        start = request.incident_started_at
        end = request.complaint_received_at
        if start is None and end is not None:
            start = end - timedelta(hours=48)
        if start is None and end is None:
            return True
        timestamp = datetime.fromtimestamp(block_timestamp, tz=timezone.utc)
        start = PipelineDateTime.normalize(start) if start is not None else None
        end = PipelineDateTime.normalize(end) if end is not None else None
        if start is not None and timestamp < start:
            return False
        if end is not None and timestamp > end:
            return False
        return True


class PipelineDateTime:
    @staticmethod
    def normalize(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


def _dominant_contract(events: list[DecodedTransferEvent]) -> str | None:
    """The token contract carrying most of the value, for balance lookups."""

    symbol = dominant_token(events)
    if symbol is None:
        return None
    totals: dict[str, float] = {}
    for event in events:
        if event.token_symbol != symbol:
            continue
        totals[event.contract_address] = totals.get(event.contract_address, 0.0) + event.amount
    if not totals:
        return None
    return max(totals.items(), key=lambda item: item[1])[0]


def _coverage_warnings(coverage: Any, conservation: Any) -> list[str]:
    warnings: list[str] = []
    if coverage is not None and coverage.inflow_from_unqueried_share >= 0.05:
        warnings.append(
            f"{coverage.inflow_from_unqueried_share:.1%} of the root's inflow comes from "
            f"{coverage.wallets_not_queried} wallet(s) that were never fetched, so that part of the case has no "
            "provenance. Raise the trace depth or narrow the window to see it."
        )
    if conservation is None:
        return warnings
    if conservation.wallets_needing_opening_balance and not conservation.balance_lookups:
        warnings.append(
            f"{conservation.wallets_needing_opening_balance} wallet(s) show more outflow than visible inflow. "
            "Opening balances are not available on this chain, so their conservation is unknown rather than broken."
        )
    if conservation.unexplained_wallets:
        warnings.append(
            f"{len(conservation.unexplained_wallets)} wallet(s) still move more value out than their opening balance "
            "plus inflow explains after the balance lookup: " + ", ".join(conservation.unexplained_wallets[:5])
        )
    return warnings
