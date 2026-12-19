from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime, timedelta, timezone

from app.core.chains import get_chain_config, resolve_rpc_url
from app.core.config import APP_DIR, Settings
from app.core.exceptions import AnalyzerError, DecodeError
from app.models.schemas import AnalysisMetadata, AnalyzeRequest, DecodedTransferEvent, SankeyPayload
import os
from pathlib import Path
from typing import Any

from app.services.cases import CaseStore
from app.services.complaint import ExchangeRegistry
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
from app.services.tron_client import TronClient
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
        feature_result = self.feature_store.analyze(
            graph,
            decoded_events,
            narrow_block_window=request.narrow_block_window,
            thresholds=request.thresholds,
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
        )
        metadata = AnalysisMetadata(
            chain=request.chain,
            history_provider=self.wallet_history,
            widen_limit=self.settings.ml_history_wallets,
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
        )
        payload = self.serializer.serialize(graph, anomalies=anomalies, report=report, metadata=metadata)
        payload.wallet_features = feature_result.wallet_features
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
            narrow_block_window=request.narrow_block_window,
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
        return payload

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
