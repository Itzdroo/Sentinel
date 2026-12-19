"""Wallet-level features for the ML risk layer.

The features are computed from the ``DecodedTransferEvent`` list the rule engine
already consumes, so scoring a case never fetches chain data a second time.
Every feature is either a ratio or a log-scaled count, which keeps the vector
comparable across cases of very different size (the public deployment scans a
five-block window).

Only behaviour measured on the wallet's own transfers goes into the score.
Rule findings and exchange touchpoints are reported next to the score as
separate evidence: folding a rule flag into the model would count the same
signal twice, and a rule the investigator can already read needs no learned
weight behind it.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from app.models.schemas import DecodedTransferEvent


FEATURE_SCHEMA_VERSION = "cupel.ml.v2"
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
    ("token_breadth", "distinct tokens moved"),
    ("active_span", "blocks between first and last transfer"),
    ("burst_ratio", "share of transfers inside one short window"),
    ("top_recipient_share", "share of value sent to one recipient"),
    ("roundtrip_ratio", "share of counterparties that sent and received"),
    ("sender_only_share", "share of counterparties that only sent"),
)

FEATURE_NAMES: tuple[str, ...] = tuple(name for name, _ in FEATURE_SPECS)
FEATURE_LABELS: dict[str, str] = dict(FEATURE_SPECS)


@dataclass
class WalletProfile:
    """One wallet's feature vector plus the evidence behind it."""

    address: str
    display_address: str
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
) -> dict[str, WalletProfile]:
    """Build a profile per wallet that appears in the traced events."""

    if not events:
        return {}

    total_in: dict[str, float] = defaultdict(float)
    total_out: dict[str, float] = defaultdict(float)
    sent_to: dict[str, Counter[str]] = defaultdict(Counter)
    received_from: dict[str, Counter[str]] = defaultdict(Counter)
    event_count: dict[str, int] = defaultdict(int)
    blocks: dict[str, list[int]] = defaultdict(list)
    tx_hashes: dict[str, list[str]] = defaultdict(list)
    outgoing: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
    block_in: dict[tuple[str, int], float] = defaultdict(float)
    block_out: dict[tuple[str, int], float] = defaultdict(float)
    tokens: dict[str, set[str]] = defaultdict(set)
    # Lowercased keys are how wallets are matched; base58 is case-sensitive, so
    # the first spelling seen is what gets reported back to the investigator.
    display: dict[str, str] = {}

    for event in events:
        sender = event.from_address.lower()
        recipient = event.to_address.lower()
        token = event.contract_address.lower()
        display.setdefault(sender, event.from_address)
        display.setdefault(recipient, event.to_address)
        total_out[sender] += event.amount
        total_in[recipient] += event.amount
        event_count[sender] += 1
        blocks[sender].append(event.block_number)
        tx_hashes[sender].append(event.tx_hash)
        tokens[sender].add(token)
        outgoing[sender].append((event.block_number, event.log_index, recipient))
        block_out[(sender, event.block_number)] += event.amount
        block_in[(recipient, event.block_number)] += event.amount
        if recipient != sender:
            sent_to[sender][recipient] += 1
            received_from[recipient][sender] += 1
            event_count[recipient] += 1
            blocks[recipient].append(event.block_number)
            tx_hashes[recipient].append(event.tx_hash)
            tokens[recipient].add(token)

    profiles: dict[str, WalletProfile] = {}
    for address in sorted(set(total_in) | set(total_out)):
        peers = set(sent_to[address]) | set(received_from[address])
        unique_peers = len(peers)
        value_in = total_in[address]
        value_out = total_out[address]
        both_ways = len(set(sent_to[address]) & set(received_from[address]))
        sender_only = len(set(received_from[address]) - set(sent_to[address]))
        features = {
            "out_in_ratio": _ratio(value_out, value_in),
            "counterparty_breadth": round(math.log1p(unique_peers), 6),
            "max_fanout": float(_max_fanout(outgoing.get(address, []), narrow_block_window)),
            "same_block_ratio": _max_same_block_ratio(address, block_in, block_out, blocks[address]),
            "activity_volume": round(math.log1p(event_count[address]), 6),
            "one_off_counterparty_ratio": round(
                sum(
                    1
                    for peer in peers
                    if sent_to[address][peer] + received_from[address][peer] == 1
                )
                / unique_peers,
                6,
            )
            if unique_peers
            else 0.0,
            "value_retention": _ratio(min(value_in, value_out), max(value_in, value_out)),
            "token_breadth": round(math.log1p(len(tokens[address])), 6),
            "active_span": round(math.log1p(max(blocks[address]) - min(blocks[address])), 6)
            if blocks[address]
            else 0.0,
            "burst_ratio": _burst_ratio(outgoing.get(address, []), event_count[address], narrow_block_window),
            "top_recipient_share": _top_share(sent_to[address], total_out[address]),
            "roundtrip_ratio": round(both_ways / unique_peers, 6) if unique_peers else 0.0,
            "sender_only_share": round(sender_only / unique_peers, 6) if unique_peers else 0.0,
        }
        profiles[address] = WalletProfile(
            address=address,
            display_address=display.get(address, address),
            features=features,
            total_in=value_in,
            total_out=value_out,
            event_count=event_count[address],
            first_block=min(blocks[address]) if blocks[address] else None,
            last_block=max(blocks[address]) if blocks[address] else None,
            tx_hashes=list(dict.fromkeys(tx_hashes[address])),
        )
    return profiles


def _ratio(numerator: float, denominator: float) -> float:
    # Clipped so one dust transfer cannot dominate a wallet's vector.
    return round(min(numerator / denominator, MAX_RATIO), 6) if denominator else 0.0


def _top_share(sent: Counter[str], total_out: float) -> float:
    if not sent or not total_out:
        return 0.0
    return round(max(sent.values()) / sum(sent.values()), 6)


def _burst_ratio(outgoing: list[tuple[int, int, str]], total: int, narrow_block_window: int) -> float:
    if not total or not outgoing:
        return 0.0
    counts = Counter(block for block, _, _ in outgoing)
    ordered = sorted(counts)
    widest = 0
    for index, block in enumerate(ordered):
        window = sum(
            counts[later] for later in ordered[index:] if 0 <= later - block <= narrow_block_window
        )
        widest = max(widest, window)
    return round(widest / total, 6)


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
