"""Wallet-level features for the ML risk layer.

The features are computed from the ``DecodedTransferEvent`` list the rule engine
already consumes, so scoring a case never fetches chain data a second time.
Every feature is either a ratio or a log-scaled count, which keeps the vector
comparable across cases of very different size (the public deployment scans a
five-block window).
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from app.models.schemas import AnomalyFinding, DecodedTransferEvent


FEATURE_SCHEMA_VERSION = "sentinel.ml.v1"
MAX_RATIO = 10.0

# Ordered (name, plain-language label). The order is part of the model-file
# contract: training and scoring both walk FEATURE_NAMES.
FEATURE_SPECS: tuple[tuple[str, str], ...] = (
    ("out_in_ratio", "value out vs value in"),
    ("counterparty_breadth", "unique counterparties"),
    ("max_fanout", "recipients inside a short window"),
    ("same_block_ratio", "same-block in and out"),
    ("activity_volume", "number of transfers"),
    ("one_off_counterparty_ratio", "share of one-off counterparties"),
    ("value_retention", "value kept vs value moved"),
    ("rule_anomaly", "sits on a rule finding"),
    ("splitter_pattern", "splitter/mixer pattern"),
    ("bridge_pattern", "bridge interaction"),
    ("flash_loan_pattern", "flash-loan pattern"),
    ("exchange_touchpoint", "touches an exchange"),
)

FEATURE_NAMES: tuple[str, ...] = tuple(name for name, _ in FEATURE_SPECS)
FEATURE_LABELS: dict[str, str] = dict(FEATURE_SPECS)

# Findings that map onto a boolean feature. Findings without an entry still set
# ``rule_anomaly`` so a wallet is never invisible to the model.
FINDING_FLAGS: dict[str, str] = {
    "splitter_mixer": "splitter_pattern",
    "bridge_activity": "bridge_pattern",
    "flash_loan": "flash_loan_pattern",
}


@dataclass
class WalletProfile:
    """One wallet's feature vector plus the evidence behind it."""

    address: str
    features: dict[str, float]
    total_in: float
    total_out: float
    event_count: int
    first_block: int | None
    last_block: int | None
    tx_hashes: list[str] = field(default_factory=list)


def build_profiles(
    events: list[DecodedTransferEvent],
    *,
    narrow_block_window: int = 2,
    exchange_addresses: frozenset[str] = frozenset(),
    findings: list[AnomalyFinding] | None = None,
) -> dict[str, WalletProfile]:
    """Build a profile per wallet that appears in the traced events."""

    if not events:
        return {}

    total_in: dict[str, float] = defaultdict(float)
    total_out: dict[str, float] = defaultdict(float)
    counterparties: dict[str, Counter[str]] = defaultdict(Counter)
    event_count: dict[str, int] = defaultdict(int)
    blocks: dict[str, list[int]] = defaultdict(list)
    tx_hashes: dict[str, list[str]] = defaultdict(list)
    outgoing: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
    block_in: dict[tuple[str, int], float] = defaultdict(float)
    block_out: dict[tuple[str, int], float] = defaultdict(float)

    for event in events:
        sender = event.from_address.lower()
        recipient = event.to_address.lower()
        total_out[sender] += event.amount
        total_in[recipient] += event.amount
        counterparties[sender][recipient] += 1
        event_count[sender] += 1
        blocks[sender].append(event.block_number)
        tx_hashes[sender].append(event.tx_hash)
        outgoing[sender].append((event.block_number, event.log_index, recipient))
        block_out[(sender, event.block_number)] += event.amount
        block_in[(recipient, event.block_number)] += event.amount
        if recipient != sender:
            counterparties[recipient][sender] += 1
            event_count[recipient] += 1
            blocks[recipient].append(event.block_number)
            tx_hashes[recipient].append(event.tx_hash)

    profiles: dict[str, WalletProfile] = {}
    for address in sorted(set(total_in) | set(total_out)):
        peers = counterparties[address]
        unique_peers = len(peers)
        value_in = total_in[address]
        value_out = total_out[address]
        features = {
            "out_in_ratio": _ratio(value_out, value_in),
            "counterparty_breadth": round(math.log1p(unique_peers), 6),
            "max_fanout": float(_max_fanout(outgoing.get(address, []), narrow_block_window)),
            "same_block_ratio": _max_same_block_ratio(address, block_in, block_out, blocks[address]),
            "activity_volume": round(math.log1p(event_count[address]), 6),
            "one_off_counterparty_ratio": round(
                sum(1 for seen in peers.values() if seen == 1) / unique_peers, 6
            )
            if unique_peers
            else 0.0,
            "value_retention": _ratio(min(value_in, value_out), max(value_in, value_out)),
            "rule_anomaly": 0.0,
            "splitter_pattern": 0.0,
            "bridge_pattern": 0.0,
            "flash_loan_pattern": 0.0,
            "exchange_touchpoint": 1.0 if exchange_addresses & set(peers) else 0.0,
        }
        profiles[address] = WalletProfile(
            address=address,
            features=features,
            total_in=value_in,
            total_out=value_out,
            event_count=event_count[address],
            first_block=min(blocks[address]),
            last_block=max(blocks[address]),
            tx_hashes=list(dict.fromkeys(tx_hashes[address])),
        )

    _apply_findings(profiles, findings or [])
    return profiles


def _apply_findings(profiles: dict[str, WalletProfile], findings: list[AnomalyFinding]) -> None:
    for finding in findings:
        flag = FINDING_FLAGS.get(finding.type)
        addresses = {finding.node} if finding.node else set()
        addresses.update(finding.path)
        for address in addresses:
            profile = profiles.get(address.lower())
            if profile is None:
                continue
            profile.features["rule_anomaly"] = 1.0
            if flag:
                profile.features[flag] = 1.0


def _ratio(numerator: float, denominator: float) -> float:
    # Clipped so one dust transfer cannot dominate a wallet's vector.
    return round(min(numerator / denominator, MAX_RATIO), 6) if denominator else 0.0


def _max_fanout(outgoing: list[tuple[int, int, str]], narrow_block_window: int) -> int:
    ordered = sorted(outgoing)
    maximum = 0
    for index, (block, _, _) in enumerate(ordered):
        recipients = {
            recipient
            for later_block, _, recipient in ordered[index:]
            if 0 <= later_block - block <= narrow_block_window
        }
        maximum = max(maximum, len(recipients))
    return maximum


def _max_same_block_ratio(
    address: str,
    block_in: dict[tuple[str, int], float],
    block_out: dict[tuple[str, int], float],
    blocks: list[int],
) -> float:
    ratios = []
    for block in set(blocks):
        incoming = block_in.get((address, block), 0.0)
        outgoing = block_out.get((address, block), 0.0)
        largest = max(incoming, outgoing)
        if largest:
            ratios.append(min(incoming, outgoing) / largest)
    return round(max(ratios, default=0.0), 6)
