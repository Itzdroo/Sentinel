from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator

from app.core.chains import CHAIN_REGISTRY


ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
TX_HASH_RE = re.compile(r"^0x[a-fA-F0-9]{64}$")
AnalysisProfile = Literal["defi_audit", "incident_response", "compliance_reporting"]


class HeuristicThresholds(BaseModel):
    """Tunable cutoffs for the forensic heuristics.

    Defaults preserve the original rule behaviour; override per request (POST
    /api/analyze) to trade recall for precision on a specific case.
    """

    model_config = ConfigDict(extra="forbid")

    peel_ratio: float = Field(default=0.9, ge=0.0, le=1.0)
    peel_min_path_length: int = Field(default=3, ge=2)
    flash_loan_in_out_ratio: float = Field(default=0.8, ge=0.0, le=1.0)
    flash_loan_min_batch: int = Field(default=2, ge=2)
    drain_ratio: float = Field(default=0.8, ge=0.0, le=1.0)
    drain_high_severity_ratio: float = Field(default=0.95, ge=0.0, le=1.0)
    rug_drain_ratio: float = Field(default=0.9, ge=0.0, le=1.0)
    rug_min_recipients: int = Field(default=3, ge=1)
    bridge_min_events: int = Field(default=6, ge=1)
    bridge_min_counterparties: int = Field(default=5, ge=1)
    splitter_min_recipients: int = Field(default=6, ge=2)
    splitter_high_severity_recipients: int = Field(default=10, ge=2)


class AnalyzeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=42, max_length=66)
    from_block: int = Field(ge=0)
    to_block: int | Literal["latest"] = "latest"
    max_depth: int = Field(default=1, ge=0, le=4)
    narrow_block_window: int = Field(default=2, ge=0, le=100)
    analysis_profile: AnalysisProfile = "incident_response"
    chain: str = "ethereum"
    max_total_logs: int | None = Field(default=None, ge=1, le=100_000)
    thresholds: HeuristicThresholds | None = None
    use_cache: bool = True
    incident_started_at: datetime | None = None
    complaint_received_at: datetime | None = None

    @field_validator("target")
    @classmethod
    def validate_target(cls, value: str) -> str:
        if ADDRESS_RE.match(value) or TX_HASH_RE.match(value):
            return value
        raise ValueError("target must be a 20-byte Ethereum address or 32-byte transaction hash")

    @field_validator("chain")
    @classmethod
    def validate_chain(cls, value: str) -> str:
        key = value.strip().lower()
        if key not in CHAIN_REGISTRY:
            raise ValueError(f"chain must be one of: {', '.join(sorted(CHAIN_REGISTRY))}")
        return key

    @field_validator("to_block", mode="before")
    @classmethod
    def validate_to_block(cls, value: object) -> int | Literal["latest"]:
        if isinstance(value, str):
            trimmed = value.strip()
            # An emptied To-block field means "scan up to the latest block".
            if not trimmed or trimmed == "latest":
                return "latest"
            if trimmed.isdigit():
                return int(trimmed)
        if isinstance(value, int):
            return value
        raise ValueError("to_block must be an integer block number or 'latest'")

    @computed_field
    @property
    def target_type(self) -> Literal["address", "transaction"]:
        return "transaction" if TX_HASH_RE.match(self.target) else "address"


class TokenMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract_address: str
    symbol: str
    decimals: int = Field(default=18, ge=0, le=255)


class DecodedTransferEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract_address: str
    event_type: Literal["erc20_transfer", "erc721_transfer"]
    asset_standard: Literal["ERC20", "ERC721"]
    from_address: str
    to_address: str
    value_raw: int = Field(ge=0)
    amount: float = Field(ge=0)
    token_symbol: str
    decimals: int = Field(ge=0, le=255)
    token_id: int | None = None
    block_number: int = Field(ge=0)
    block_timestamp: int = Field(ge=0)
    tx_hash: str
    log_index: int = Field(ge=0)
    depth: int = Field(default=0, ge=0, le=4)


class GraphNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    kind: Literal["wallet", "transaction"] = "wallet"
    subtitle: str | None = None
    detail: str | None = None
    total_in: float = 0.0
    total_out: float = 0.0
    role: str | None = None
    tags: list[str] = Field(default_factory=list)
    risk_score: float = Field(default=0.0, ge=0.0, le=1.0)
    tx_hashes: list[str] = Field(default_factory=list)
    report_hint: str | None = None


class GraphLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: int
    target: int
    value: float = Field(ge=0)
    tx_hash: str
    tx_hashes: list[str] = Field(default_factory=list)
    token: str
    kind: Literal["wallet_to_transaction", "transaction_to_wallet", "wallet_to_wallet"] = "wallet_to_transaction"
    asset_standard: str = ""
    event_type: str = ""
    token_id: int | None = None
    timestamp: int | None = None
    transfer_count: int = Field(default=1, ge=1)


class AnomalyFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["peeling_chain", "splitter_mixer", "flash_loan", "liquidity_drain", "rug_pull", "bridge_activity"]
    severity: Literal["low", "medium", "high"]
    description: str
    node: str | None = None
    path: list[str] = Field(default_factory=list)
    tx_hashes: list[str] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)


class WalletFeatureVector(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str
    address: str
    contract_address: str
    token_symbol: str
    event_count: int = Field(ge=0)
    total_in: float = Field(ge=0)
    total_out: float = Field(ge=0)
    unique_counterparty_count: int = Field(ge=0)
    out_in_ratio: float = Field(ge=0)
    max_outgoing_fanout: int = Field(ge=0)
    max_same_block_in_out_ratio: float = Field(ge=0, le=1)
    first_block: int | None = Field(default=None, ge=0)
    last_block: int | None = Field(default=None, ge=0)


class ProtocolRoleFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address: str
    role: Literal[
        "swap_router_candidate",
        "liquidity_pool_candidate",
        "dispersal_hub",
        "collector_wallet",
        "exchange_candidate",
        "bridge_candidate",
    ]
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: dict[str, Any] = Field(default_factory=dict)


class RankedDispersalCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address: str
    rank: int = Field(ge=1)
    score: float = Field(ge=0.0, le=1.0)
    total_value: float = Field(default=0.0, ge=0.0)
    hops: int = Field(default=1, ge=1)
    is_exchange: bool = False
    justification: str


class UseCaseReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: AnalysisProfile
    title: str
    summary: str
    key_metrics: dict[str, Any] = Field(default_factory=dict)
    highlights: list[str] = Field(default_factory=list)
    recommended_actions: list[str] = Field(default_factory=list)
    protocol_roles: list[ProtocolRoleFinding] = Field(default_factory=list)
    ranked_dispersal_candidates: list[RankedDispersalCandidate] = Field(default_factory=list)
    report_version: str = "1.1.0"


class AnalysisMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chain: str = "ethereum"
    target: str
    target_type: Literal["address", "transaction"]
    analysis_profile: AnalysisProfile
    from_block: int
    to_block: int | Literal["latest"]
    max_depth: int
    raw_log_count: int
    decoded_event_count: int
    graph_node_count: int
    graph_link_count: int
    full_graph_node_count: int = 0
    full_graph_link_count: int = 0
    visible_graph_node_count: int = 0
    visible_graph_link_count: int = 0
    cache_status: Literal["disabled", "hit", "miss"] = "disabled"
    timeline_start_at: datetime | None = None
    timeline_end_at: datetime | None = None
    feature_schema_version: str = "cupel.transfer.v1"
    feature_count: int = Field(default=0, ge=0)
    report_version: str = "1.1.0"
    warnings: list[str] = Field(default_factory=list)


class ExitHop(BaseModel):
    """First transfer out of the traced wallet that is not infrastructure."""

    model_config = ConfigDict(extra="forbid")

    address: str
    tx_hash: str
    block_number: int = Field(ge=0)
    amount: float = Field(ge=0)
    token_symbol: str
    skipped_addresses: list[str] = Field(default_factory=list)


class MlRiskDriver(BaseModel):
    """One feature's push on a wallet's risk score, in log-odds."""

    model_config = ConfigDict(extra="forbid")

    feature: str
    label: str
    value: float
    weight: float
    contribution: float
    direction: Literal["raises", "lowers"]


class MlFlowShare(BaseModel):
    """How much of one token's traced flow a wallet carries."""

    model_config = ConfigDict(extra="forbid")

    token: str
    token_address: str
    share: float = Field(ge=0.0, le=1.0)


class MlWalletRisk(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rank: int = Field(ge=1)
    address: str
    score: float = Field(ge=0.0, le=1.0)
    band: Literal["low", "medium", "high"]
    hops_from_exit_hop: int | None = Field(default=None, ge=1)
    discovered: bool = False
    # Largest single-token share of the traced flow, for ordering. It is a share of
    # that token's flow, not of the case, so it is never shown without its token.
    flow_share: float | None = Field(default=None, ge=0.0, le=1.0)
    # The token the headline share was measured in, so it reads as "100% of USDT
    # flow". Optional: a client that does not have it falls back to a bare share.
    flow_token: str | None = None
    # Share of the traced flow weighted by how much of the case each token accounts
    # for. This is the ordering key for the discovery section.
    flow_weight: float | None = Field(default=None, ge=0.0, le=1.0)
    flow_by_token: list["MlFlowShare"] = Field(default_factory=list)
    drivers: list[MlRiskDriver] = Field(default_factory=list)
    evidence_tx_hashes: list[str] = Field(default_factory=list)
    explanation: str


class MlRiskAssessment(BaseModel):
    """Model ranking for one case, led by the structural exit hop."""

    model_config = ConfigDict(extra="forbid")

    model_name: str
    model_version: str
    trained_on: str
    feature_schema_version: str
    decision_threshold: float = Field(ge=0.0, le=1.0)
    exit_hop: ExitHop | None = None
    ranking: list[MlWalletRisk] = Field(default_factory=list)
    # Traced wallets scored for the risk ranking. Discovered wallets are counted
    # separately, so the two always add up and neither hides the other.
    wallets_scored: int = Field(default=0, ge=0)
    discovered_wallets: int = Field(default=0, ge=0)
    # Three or four sentences a non-specialist can read, composed from the facts above
    # rather than written: every clause restates a number already in this assessment.
    plain_summary: str | None = None
    # Set when the case is not on the chain the model was fitted on. The score still
    # ranks wallets against each other, but it is not a calibrated probability there,
    # and the response says so rather than leaving the reader to infer it.
    chain_caveat: str | None = None
    # Discovered wallets are about flow, not risk, so they are not sorted as if they
    # were candidates for the same list: the traced ranking stays risk-ordered and
    # this one is ordered by share of the traced flow.
    discovery_ranking: list[MlWalletRisk] = Field(default_factory=list)
    discovery_note: str | None = None
    note: str


class SankeyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    nodes: list[GraphNode]
    links: list[GraphLink]
    anomalies: list[AnomalyFinding]
    wallet_features: list[WalletFeatureVector] = Field(default_factory=list)
    report: UseCaseReport
    metadata: AnalysisMetadata
    ml_risk: MlRiskAssessment | None = None


class CaseCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    notes: str | None = Field(default=None, max_length=2000)
    request: AnalyzeRequest


class CaseSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str
    name: str
    chain: str
    target: str
    analysis_profile: AnalysisProfile
    created_at: int = Field(ge=0)
    notes: str | None = None


class CaseRecord(CaseSummary):
    request: AnalyzeRequest
    payload: SankeyPayload

class TimelineEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp: int | None = None
    block_number: int | None = Field(default=None, ge=0)
    description: str


class ExchangeTouchpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address: str
    exchange_name: str | None = None
    transfer_count: int = Field(default=0, ge=0)
    total_value: float = Field(default=0.0, ge=0)
    first_seen_at: int | None = None
    last_seen_at: int | None = None


class FreezeRequestDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exchange_address: str
    exchange_name: str | None = None
    subject: str
    body: str
    evidence_tx_hashes: list[str] = Field(default_factory=list)


class ComplaintPackage(BaseModel):
    """Police/regulator-ready package for a traced incident."""

    model_config = ConfigDict(extra="forbid")

    title: str
    generated_at: int = Field(ge=0)
    chain: str
    target: str
    complainant_name: str | None = None
    complaint_reference: str | None = None
    plain_language_summary: list[str] = Field(default_factory=list)
    timeline: list[TimelineEntry] = Field(default_factory=list)
    suspected_wallets: list[str] = Field(default_factory=list)
    exchange_touchpoints: list[ExchangeTouchpoint] = Field(default_factory=list)
    freeze_requests: list[FreezeRequestDraft] = Field(default_factory=list)
    findings_summary: list[str] = Field(default_factory=list)
    recommended_actions: list[str] = Field(default_factory=list)


class ComplaintReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request: AnalyzeRequest
    complainant_name: str | None = Field(default=None, max_length=200)
    complaint_reference: str | None = Field(default=None, max_length=100)


class WatchlistCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chain: str = "ethereum"
    address: str = Field(min_length=42, max_length=42)
    label: str | None = Field(default=None, max_length=200)

    @field_validator("address")
    @classmethod
    def validate_address(cls, value: str) -> str:
        if not ADDRESS_RE.match(value):
            raise ValueError("address must be a 20-byte hex address")
        return value

    @field_validator("chain")
    @classmethod
    def validate_chain(cls, value: str) -> str:
        key = value.strip().lower()
        if key not in CHAIN_REGISTRY:
            raise ValueError(f"chain must be one of: {', '.join(sorted(CHAIN_REGISTRY))}")
        return key


class WatchlistEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    watch_id: str
    chain: str
    address: str
    label: str | None = None
    created_at: int = Field(ge=0)
    last_checked_block: int | None = Field(default=None, ge=0)


class WatchlistAlert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alert_id: str
    watch_id: str
    chain: str
    watched_address: str
    tx_hash: str
    block_number: int = Field(ge=0)
    direction: Literal["incoming", "outgoing"]
    counterparty: str
    detected_at: int = Field(ge=0)
