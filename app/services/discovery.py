"""Address-centric discovery: follow the value, stop at the exits.

A case starts from a block window, and a window is a slice of time rather than a
slice of the flow. Measured on 229 labelled scam wallets, a window starting at the
suspect's first inbound transfer shows 3.6% of that suspect's downstream
counterparties at the deployed five-block cap, 12.9% at 100 blocks, and 40.6% at
30,000 blocks - the width that needs a paid RPC plan. A mule spreads its outgoing
transfers over days, so widening the window mostly buys time that does not contain
the next hop.

This module walks the transfers instead, and it walks them by value. Each wallet
that receives part of the traced flow carries a share of it, and that share splits
across that wallet's own outgoing transfers in proportion to the amounts moved. The
share is unit-safe because it never adds amounts across tokens: every split happens
inside one token contract, against that wallet's own outflow in that token.

Two consequences matter for a filing:

* selection inside the wallet budget is by share of the traced flow, so a case that
  hits the cap keeps the wallets carrying the most of the money rather than the
  first ones found;
* the walk records where the trail goes cold, and why - a known exchange, a wallet
  still holding what it received, a share below the threshold, the depth limit, or
  the wallet budget.

Everything is bounded on purpose, because every visited wallet is an API call:
depth, a per-case wallet budget and a minimum share are all configuration, and the
provider it uses is the same wallet-history provider (and TTL cache) the scoring
path uses, so a wallet fetched here is already fetched for scoring.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.models.schemas import DecodedTransferEvent
from app.services.plain_text import count as fmt_count

MAX_DISCOVERY_DEPTH = 4
MAX_DISCOVERY_WALLETS = 500
DEFAULT_DISCOVERY_DEPTH = 2
# The median depth-2 walk from a suspect visits 73 wallets, so this default caps a
# p90 case without clipping a normal one.
DEFAULT_DISCOVERY_WALLETS = 75
DEFAULT_MIN_SHARE = 0.01

COLD_EXCHANGE = "known_exchange"
COLD_HELD = "held_position"
COLD_THRESHOLD = "below_threshold"
COLD_DEPTH = "past_depth"
COLD_BUDGET = "past_wallet_budget"

COLD_LABELS = {
    COLD_EXCHANGE: "reached a known exchange",
    COLD_HELD: "still holding what they received",
    COLD_THRESHOLD: "received less than the value threshold",
    COLD_DEPTH: "past the discovery depth",
    COLD_BUDGET: "past the per-case wallet budget",
}


@dataclass(frozen=True)
class DiscoveryBudget:
    """How much discovery a deployment is willing to pay for."""

    depth: int = DEFAULT_DISCOVERY_DEPTH
    wallets: int = DEFAULT_DISCOVERY_WALLETS
    min_share: float = DEFAULT_MIN_SHARE

    def __post_init__(self) -> None:
        if not 0 <= self.depth <= MAX_DISCOVERY_DEPTH:
            raise ValueError(f"discovery depth must be 0-{MAX_DISCOVERY_DEPTH}, got {self.depth}")
        if not 1 <= self.wallets <= MAX_DISCOVERY_WALLETS:
            raise ValueError(f"discovery wallet budget must be 1-{MAX_DISCOVERY_WALLETS}, got {self.wallets}")
        if not 0.0 <= self.min_share < 1.0:
            raise ValueError(f"discovery minimum share must be in [0, 1), got {self.min_share}")

    @property
    def enabled(self) -> bool:
        return self.depth > 0


@dataclass
class DiscoveryTrail:
    """What a walk found, how much of the flow each wallet carries, and where it stopped."""

    events: list[DecodedTransferEvent] = field(default_factory=list)
    # The share of the traced flow a wallet carries, per token contract. This is the
    # honest shape: a wallet can carry all of one token's flow and a sliver of
    # another, and a single number cannot say which.
    flow_by_token: dict[str, dict[str, float]] = field(default_factory=dict)
    token_symbols: dict[str, str] = field(default_factory=dict)
    # The largest single-token share. Useful for ordering inside the budget, and
    # misleading on its own: it is a share of that token's flow, not of the case.
    # ``flow_token`` names the token that share was measured in, so the number can
    # always be read as "100% of USDT" rather than a bare percentage.
    flow_share: dict[str, float] = field(default_factory=dict)
    flow_token: dict[str, str] = field(default_factory=dict)
    # The share weighted by how much of each token this case actually traced, so a
    # dust token cannot outrank the token the case is about. This is the number the
    # budget selects on and the discovery section is ordered by.
    flow_weight: dict[str, float] = field(default_factory=dict)
    # How much of the case each token accounts for, so any ordering of per-token shares
    # can break ties the same way the walk does.
    case_weights: dict[str, float] = field(default_factory=dict)
    cold: list[tuple[str, str]] = field(default_factory=list)
    visited: list[str] = field(default_factory=list)

    def note(self, ranked: int | None = None) -> str | None:
        """One sentence, with the numbers the section actually shows.

        ``ranked`` is how many discovered wallets made it into the ranked section, so
        the sentence and the table cannot disagree: a wallet excluded from ranking (an
        exit hop, a token contract) is counted in the walk and not in the section, and
        a reader is told which is which.
        """

        if not self.visited and not self.cold:
            return None
        parts = [f"Discovery followed the flow through {fmt_count(len(self.visited), 'wallet')}"]
        if ranked is not None:
            parts[0] += f" and ranks {ranked} of them"
        if self.events:
            parts[0] += f", adding {fmt_count(len(self.events), 'transfer')} to the assessment"
        counts: dict[str, int] = {}
        for _, reason in self.cold:
            counts[reason] = counts.get(reason, 0) + 1
        if counts:
            cold = ", ".join(
                f"{fmt_count(counts[reason], 'wallet')} {COLD_LABELS.get(reason, reason)}"
                for reason in sorted(counts)
            )
            parts.append(f"the trail goes cold: {cold}")
        return "; ".join(parts) + "."


class ExpansionDiscovery:
    """Walk outwards from the case target, splitting value in proportion to transfers."""

    def __init__(self, provider, budget: DiscoveryBudget | None = None) -> None:
        self.provider = provider
        self.budget = budget or DiscoveryBudget()

    def expand(
        self,
        events: list[DecodedTransferEvent],
        target: str,
        *,
        exchange_addresses: frozenset[str] = frozenset(),
    ) -> DiscoveryTrail:
        trail = DiscoveryTrail()
        if self.provider is None or not self.budget.enabled or not events:
            return trail

        root = target.lower()
        exchanges = {address.lower() for address in exchange_addresses}
        known = {(event.tx_hash, event.log_index) for event in events}
        already_cold: set[str] = set()

        best_tokens: dict[str, dict[str, float]] = {}
        case_weights = self._case_token_weights(events)
        trail.case_weights = dict(case_weights)
        # The case target holds all of every token it moved, so each token starts at 1.0
        # and splits from there, token by token.
        root_shares = {contract: 1.0 for contract in case_weights}
        best_tokens.update(self._split(events, root, root_shares))
        frontier = {
            child: self._weight(split, case_weights) for child, split in best_tokens.items()
        }
        for event in events:
            trail.token_symbols.setdefault(event.contract_address.lower(), event.token_symbol)
        for hop in range(1, self.budget.depth + 1):
            if not frontier:
                break
            next_frontier: dict[str, float] = {}
            for address, share in sorted(frontier.items(), key=lambda item: (-item[1], item[0])):
                if address in trail.flow_share or address == root:
                    continue
                if len(trail.visited) >= self.budget.wallets:
                    if address not in already_cold:
                        already_cold.add(address)
                        trail.cold.append((address, COLD_BUDGET))
                    continue
                # The threshold filters on the wallet's own share of the token flow it
                # received, not on the case-weighted number: a wallet carrying a minor
                # token is still part of the trail and belongs in the report, low down.
                # The weight is only ever used for ordering.
                raw_share = max(best_tokens.get(address, {}).values(), default=0.0)
                if raw_share < self.budget.min_share:
                    if address not in already_cold:
                        already_cold.add(address)
                        trail.cold.append((address, COLD_THRESHOLD))
                    continue
                token_shares = dict(best_tokens.get(address, {}))
                trail.flow_by_token[address] = token_shares
                trail.flow_share[address] = max(token_shares.values(), default=0.0)
                trail.flow_weight[address] = self._weight(token_shares, case_weights)
                trail.flow_token[address] = self._top_token(
                    best_tokens.get(address, {}), trail.token_symbols, case_weights
                )
                if address in exchanges:
                    trail.cold.append((address, COLD_EXCHANGE))
                    continue
                trail.visited.append(address)
                history = self.provider.history(address)
                for event in history:
                    key = (event.tx_hash, event.log_index)
                    if key in known:
                        continue
                    known.add(key)
                    trail.events.append(event.model_copy(update={"depth": min(hop, 4)}))
                for event in history:
                    trail.token_symbols.setdefault(event.contract_address.lower(), event.token_symbol)
                # A wallet that converts the flow into another token would drop off the
                # trail if only tokens we saw it receive were followed, so a token it
                # moves without our having seen it arrive is attributed at the wallet's
                # headline share. That keeps the leg visible and still never lets a child
                # exceed its parent.
                headline = max(token_shares.values(), default=0.0)
                outgoing_shares = {
                    event.contract_address.lower(): token_shares.get(
                        event.contract_address.lower(), headline
                    )
                    for event in history
                    if event.from_address.lower() == address
                }
                children = self._split(history, address, outgoing_shares)
                if not children:
                    trail.cold.append((address, COLD_HELD))
                for child, split in children.items():
                    if child in trail.flow_share or child == root:
                        continue
                    entry = best_tokens.setdefault(child, {})
                    for contract, token_share in split.items():
                        entry[contract] = max(entry.get(contract, 0.0), token_share)
                    next_frontier[child] = max(
                        next_frontier.get(child, 0.0), self._weight(entry, case_weights)
                    )
            frontier = next_frontier
            if hop == self.budget.depth and frontier:
                for address in frontier:
                    trail.cold.append((address, COLD_DEPTH))

        trail.cold.sort(key=lambda item: (item[1], item[0]))
        return trail

    @staticmethod
    def _case_token_weights(events: list[DecodedTransferEvent]) -> dict[str, float]:
        """How much of this case each token contract accounts for.

        Counted in transfers rather than amounts, because amounts in different
        tokens cannot be compared without a price. The result is a share of the
        case's own traced transfers, so the token the case is mostly about carries
        the most weight and a token that appears once carries almost none.
        """

        counts: dict[str, int] = {}
        for event in events:
            contract = event.contract_address.lower()
            counts[contract] = counts.get(contract, 0) + 1
        total = sum(counts.values())
        if not total:
            return {}
        return {contract: count / total for contract, count in counts.items()}

    @staticmethod
    def _weight(split: dict[str, float], case_weights: dict[str, float]) -> float:
        """A wallet's per-token shares, weighted by how much of the case each token is."""

        if not split:
            return 0.0
        return min(1.0, sum(share * case_weights.get(contract, 0.0) for contract, share in split.items()))

    @staticmethod
    def _top_token(
        split: dict[str, float], symbols: dict[str, str], case_weights: dict[str, float]
    ) -> str:
        """The token the headline share was measured in.

        Ties are broken toward the token the case is mostly about, then by address.
        Two tokens can both be at 1.0 - an impostor contract that imitates USDT and the
        real one, say - and picking the impostor would name a token that accounts for
        none of the case, so the tie has to follow the case weight rather than the
        order the dict happens to hold.
        """

        if not split:
            return "UNKNOWN"
        contract = sorted(
            split.items(), key=lambda item: (-item[1], -case_weights.get(item[0], 0.0), item[0])
        )[0][0]
        return symbols.get(contract, "UNKNOWN")

    @staticmethod
    def _split(
        events: list[DecodedTransferEvent], address: str, parent_shares: dict[str, float]
    ) -> dict[str, dict[str, float]]:
        """Split ``share`` across a wallet's outgoing transfers, per token contract.

        Two properties have to hold at once. Unit safety: amounts are only ever
        compared inside one token contract, so USDT is never added to SHIB.
        Conservation: a child can never carry more of the traced flow than its
        parent did, and within a single token the children's shares sum to at most
        the parent's share of that token.

        A wallet that moves two different tokens to the same child therefore takes
        the larger of its two per-token shares rather than their sum. The share
        measures how much of one traced flow a wallet carries, and a flow cannot
        arrive twice.
        """

        totals: dict[str, float] = {}
        for event in events:
            if event.from_address.lower() == address:
                key = event.contract_address.lower()
                totals[key] = totals.get(key, 0.0) + event.amount

        # Sum a child's transfers in a token before dividing, so four transfers to the
        # same address count as what they are: one recipient taking the whole outflow,
        # not four recipients taking a quarter each.
        amounts: dict[str, dict[str, float]] = {}
        for event in events:
            if event.from_address.lower() != address:
                continue
            child = event.to_address.lower()
            contract = event.contract_address.lower()
            entry = amounts.setdefault(child, {})
            entry[contract] = entry.get(contract, 0.0) + event.amount

        split: dict[str, dict[str, float]] = {}
        for child, per_token in amounts.items():
            for contract, amount in per_token.items():
                total = totals.get(contract, 0.0)
                parent_share = parent_shares.get(contract, 0.0)
                if total <= 0 or parent_share <= 0:
                    continue
                split.setdefault(child, {})[contract] = min(
                    parent_share * amount / total, parent_share
                )
        return split
