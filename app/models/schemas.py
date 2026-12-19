from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

from app.core.addressing import is_tron_address
from app.core.chains import CHAIN_REGISTRY, get_chain_config


ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
TX_HASH_RE = re.compile(r"^0x[a-fA-F0-9]{64}$")
# TRON transaction ids are the same 32 bytes without the 0x prefix.
TRON_TX_HASH_RE = re.compile(r"^[a-fA-F0-9]{64}$")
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

    target: str = Field(min_length=34, max_length=66)
    from_block: int = Field(ge=0)
    to_block: int | Literal["latest"] = "latest"
    max_depth: int = Field(default=2, ge=0, le=4)
    # A duration, not a block count: 24s is two Ethereum blocks and eight
    # TRON blocks, which is the point. Converted per chain in one place.
    narrow_window_seconds: float = Field(default=24.0, ge=0, le=1200)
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
        candidate = value.strip()
        if ADDRESS_RE.match(candidate) or TX_HASH_RE.match(candidate) or TRON_TX_HASH_RE.match(candidate):
            return candidate
        if is_tron_address(candidate):
            return candidate
        raise ValueError(
            "target must be a 20-byte EVM address, a TRON address (T...), or a 32-byte transaction hash"
        )

    @model_validator(mode="after")
    def validate_target_for_chain(self) -> "AnalyzeRequest":
        family = get_chain_config(self.chain).family
        if family == "tron":
            if not (is_tron_address(self.target) or TRON_TX_HASH_RE.match(self.target)):
                raise ValueError("target must be a TRON address (T...) or a 32-byte TRON transaction hash")
        elif not (ADDRESS_RE.match(self.target) or TX_HASH_RE.match(self.target)):
            raise ValueError(
                f"target must be a 20-byte address or 32-byte transaction hash on {self.chain}"
            )
        return self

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
        return (
            "transaction"
            if TX_HASH_RE.match(self.target) or TRON_TX_HASH_RE.match(self.target)
            else "address"
        )


class TokenMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract_address: str
    symbol: str
    decimals: int = Field(default=18, ge=0, le=255)


class DecodedTransferEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract_address: str
    event_type: Literal["erc20_transfer", "erc721_transfer", "trc20_transfer"]
    asset_standard: Literal["ERC20", "ERC721", "TRC20"]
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
    # A finding computed from a wallet whose transfer rows were cut is a weaker
    # claim than one computed from the whole list, and the reader has to see
    # that on the finding rather than in a payload warning nobody opens.
    partial: bool = False
    partial_note: str | None = None


class RuleOutcome(BaseModel):
    """Why a rule produced nothing, or produced less than its conditions allow.

    An empty findings panel looks identical to a clean case. This is the record
    of what each rule saw and which single condition excluded the rest, so an
    investigator can tell "nothing happened" from "the rule could not look".
    """

    model_config = ConfigDict(extra="forbid")

    rule: str
    findings: int = 0
    candidates: int = 0
    declined_by: str | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    note: str | None = None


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
    # Same vocabulary as AnomalyFinding: the number on the card is a total over
    # a transfer list that was cut, and a reader who quotes it has to know.
    partial: bool = False
    partial_note: str | None = None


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
    coverage: TraceCoverage | None = None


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


class MlWalletRisk(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rank: int = Field(ge=1)
    address: str
    score: float = Field(ge=0.0, le=1.0)
    band: Literal["low", "medium", "high"]
    hops_from_exit_hop: int | None = Field(default=None, ge=1)
    drivers: list[MlRiskDriver] = Field(default_factory=list)
    evidence_tx_hashes: list[str] = Field(default_factory=list)
    explanation: str


class MlRecipient(BaseModel):
    """A wallet that only received inside the case window, so it carries no score.

    Reported so the investigator still sees where the money went, without a
    number that would read as a judgement about the wallet.
    """

    model_config = ConfigDict(extra="forbid")

    address: str
    received_from: str
    amount: float = Field(ge=0)
    token_symbol: str
    block_number: int = Field(ge=0)
    tx_hash: str
    hops_from_exit_hop: int | None = Field(default=None, ge=1)


class MlRiskAssessment(BaseModel):
    """Model ranking for one case, led by the structural exit hop."""

    model_config = ConfigDict(extra="forbid")

    chain: str = "ethereum"
    model_name: str
    model_version: str
    trained_on: str
    feature_schema_version: str
    decision_threshold: float = Field(ge=0.0, le=1.0)
    exit_hop: ExitHop | None = None
    ranking: list[MlWalletRisk] = Field(default_factory=list)
    recipients: list[MlRecipient] = Field(default_factory=list)
    recipients_total: int = Field(default=0, ge=0)
    window_only_note: str | None = None
    wallets_scored: int = Field(default=0, ge=0)
    note: str


class TransferCoverage(BaseModel):
    """One address whose transfer list was cut short, and by how much.

    The cut is by value, not by time: the transfers that survive are the
    largest ones, so a big exit is never dropped in favour of a thousand dust
    rows. The counts here say exactly what was left out so a downstream reader
    can tell a complete wallet from a partial one.
    """

    model_config = ConfigDict(extra="forbid")

    address: str
    reason: Literal["value_cap", "page_budget"]
    total_rows: int = Field(ge=0)
    kept_rows: int = Field(ge=0)
    dropped_rows: int = Field(ge=0)
    dropped_value: float | None = Field(default=None, ge=0)
    largest_dropped_value: float | None = Field(default=None, ge=0)
    token_symbol: str | None = None


class TraceCoverage(BaseModel):
    """How much of a case the fetch actually reached.

    ``inflow_from_unqueried_wallets`` is the part of the root's inflow that
    comes from wallets whose own transfers were never fetched, so its
    provenance cannot be checked. It is the number that says whether a claim
    like "this wallet's money came from the root" can be made at all.
    """

    model_config = ConfigDict(extra="forbid")

    requested_depth: int = Field(default=0, ge=0)
    depth_reached: int = Field(default=0, ge=0)
    wallets_discovered: int = Field(default=0, ge=0)
    wallets_queried: int = Field(default=0, ge=0)
    wallets_not_queried: int = Field(default=0, ge=0)
    inflow_from_unqueried_wallets: float = Field(default=0.0, ge=0)
    inflow_from_unqueried_share: float = Field(default=0.0, ge=0.0, le=1.0)
    truncated: list[TransferCoverage] = Field(default_factory=list)


class WalletConservation(BaseModel):
    """Inflow, outflow and the balance the wallet started the window with."""

    model_config = ConfigDict(extra="forbid")

    address: str
    token_symbol: str | None = None
    inflow: float = Field(default=0.0, ge=0)
    outflow: float = Field(default=0.0, ge=0)
    opening_balance: float | None = None
    closing_balance: float | None = None
    retained: float | None = None
    # outflow / (opening balance + inflow): 1.0 is a pure pass-through and
    # anything above 1.0 is value the fetch cannot account for.
    outflow_ratio: float | None = None
    balance_method: Literal["live", "derived_from_live", "not_available"] = "not_available"
    complete: bool = True
    note: str | None = None


class ConservationReport(BaseModel):
    """Per-wallet conservation, as a sanity check on a trace.

    Conservation is not a finding. It says whether the transfers the trace saw
    can explain the value that moved, and it is reported as coverage so a
    reader can tell "this wallet passed value through" from "this wallet looks
    like it created value because the fetch started after its balance did".
    """

    model_config = ConfigDict(extra="forbid")

    token_symbol: str | None = None
    window_start_block: int = Field(default=0, ge=0)
    window_end_block: int = Field(default=0, ge=0)
    window_ends_at_head: bool = True
    wallets: list[WalletConservation] = Field(default_factory=list)
    conserving_wallets: int = Field(default=0, ge=0)
    wallets_needing_opening_balance: int = Field(default=0, ge=0)
    unexplained_wallets: list[str] = Field(default_factory=list)
    balance_lookups: int = Field(default=0, ge=0)
    balance_lookup_limit: int = Field(default=0, ge=0)


class TrailHop(BaseModel):
    """One forward step of the trail, with the timing that justifies it."""

    model_config = ConfigDict(extra="forbid")

    depth: int = Field(ge=1)
    from_address: str
    to_address: str
    amount: float = Field(ge=0)
    #: The part of ``amount`` that arrived from the trail rather than from the
    #: wallet's own business. A hub that moves a million cannot be credited with
    #: a million just because the trail passed through it.
    attributed_amount: float = Field(default=0.0, ge=0)
    token_symbol: str
    tx_hash: str
    block_number: int = Field(ge=0)
    timestamp: int | None = None
    # Seconds between the inflow that funded this wallet and this payout.
    lag_seconds: int | None = None
    method: Literal["direct", "time_adjacent_peel", "time_fifo"] = "direct"
    recipient_transfer_count: int = Field(default=0, ge=0)
    recipient_fresh: bool = False


class DustLink(BaseModel):
    """A dust transfer that tags an address seconds from a large payout."""

    model_config = ConfigDict(extra="forbid")

    from_address: str
    tagged_address: str
    dust_amount: float = Field(ge=0)
    anchor_amount: float = Field(ge=0)
    anchor_tx_hash: str
    lag_seconds: int = Field(ge=0)


class TrailOtherOutflow(BaseModel):
    """Value that left the root in a token the trail did not follow.

    The walk follows one token, so every other token, and every NFT, leaving the
    root is outside it. This is counted from the decoded transfers of the whole
    case, not from the drawn graph: the picture keeps only the wallets that
    matter to the reader, and a count taken from it is a count of what was drawn.
    """

    model_config = ConfigDict(extra="forbid")

    token_symbol: str | None = None
    asset_standard: str | None = None
    transfer_count: int = Field(default=0, ge=0)
    total_amount: float = Field(default=0.0, ge=0)


class TrailReport(BaseModel):
    """The forward trail from the root, linked by time and adjacency.

    Amount is a filter here, not a key: an inflow and an outflow are joined
    because one follows the other in time through the same wallet, not because
    their amounts match. That is the only linking rule that survived the real
    case, where every outflow at the main hub had a median of 48 equally valid
    amount matches.
    """

    model_config = ConfigDict(extra="forbid")

    root: str
    #: The token this trail followed. The walk is per-token by construction: a
    #: payout is only a step if it is denominated in this token, so a case that
    #: moved other tokens, or NFTs, has no trail for them. Saying which token was
    #: followed is what keeps a per-token answer from reading as a statement
    #: about the whole wallet.
    token_symbol: str | None = None
    max_hops: int = Field(default=0, ge=0)
    hops: list[TrailHop] = Field(default_factory=list)
    dust_links: list[DustLink] = Field(default_factory=list)
    wallets_on_trail: int = Field(default=0, ge=0)
    value_on_trail: float = Field(default=0.0, ge=0)
    #: Value that left the root in the window, before any attribution.
    root_outflow: float = Field(default=0.0, ge=0)
    #: Value placed on a specific transfer at the deepest hop reached.
    attributed_value: float = Field(default=0.0, ge=0)
    attributed_depth: int = Field(default=0, ge=0)
    attributed_share_of_root: float = Field(default=0.0, ge=0.0, le=1.0)
    case_value: float = Field(default=0.0, ge=0)
    value_share: float = Field(default=0.0, ge=0.0, le=1.0)
    dust_threshold: float = Field(default=0.0, ge=0)
    unattributed_outflows: int = Field(default=0, ge=0)
    #: What left the root in tokens this walk did not follow, from the decoded
    #: transfers rather than from the drawn graph. Without it, "nothing was placed
    #: on a trail" reads as a statement about the wallet.
    other_outflows: list[TrailOtherOutflow] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class SankeyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    nodes: list[GraphNode]
    links: list[GraphLink]
    anomalies: list[AnomalyFinding]
    rule_outcomes: list[RuleOutcome] = Field(default_factory=list)
    wallet_features: list[WalletFeatureVector] = Field(default_factory=list)
    report: UseCaseReport
    metadata: AnalysisMetadata
    ml_risk: MlRiskAssessment | None = None
    coverage: TraceCoverage | None = None
    conservation: ConservationReport | None = None
    trail: TrailReport | None = None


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
    address: str = Field(min_length=34, max_length=66)
    label: str | None = Field(default=None, max_length=200)

    @field_validator("chain")
    @classmethod
    def validate_chain(cls, value: str) -> str:
        key = value.strip().lower()
        if key not in CHAIN_REGISTRY:
            raise ValueError(f"chain must be one of: {', '.join(sorted(CHAIN_REGISTRY))}")
        return key

    @model_validator(mode="after")
    def validate_address_for_chain(self) -> "WatchlistCreateRequest":
        if get_chain_config(self.chain).family == "tron":
            if not is_tron_address(self.address):
                raise ValueError("address must be a TRON address (T...)")
        elif not ADDRESS_RE.match(self.address):
            raise ValueError("address must be a 20-byte hex address")
        return self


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
