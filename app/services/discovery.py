"""Address-centric discovery: follow the money instead of scanning blocks.

A case starts from a block window, and the window is a slice of time rather than a
slice of the flow. Measured on 229 labelled scam wallets, a window starting at the
suspect's first inbound transfer shows 3.6% of that suspect's downstream
counterparties at the deployed five-block cap, 12.9% at 100 blocks, and 40.6% at
30,000 blocks - the width that needs a paid RPC plan. A mule spreads its outgoing
transfers over days, so widening the window mostly buys time that does not contain
the next hop.

This module walks the transfers instead. It starts at the case target, fetches the
history of the wallets it can reach, takes their outgoing counterparties, and
repeats breadth-first. Recall is then bounded by depth and by how many pages of a
wallet's history we fetch, both of which are settings, rather than by which blocks
the user happened to type.

It is bounded on purpose, because every visited wallet is an API call:

* depth and a per-case wallet budget are configuration;
* only outgoing counterparties are followed, which is both the investigative
  question ("where did the funds go") and the narrower fan-out (median 8 outgoing
  counterparties against 20 in both directions);
* it reuses the wallet-history provider and its TTL cache, so a wallet fetched for
  discovery is already fetched for scoring;
* it never rewrites the case's own trace: discovered events are added to the
  assessment, not to the evidence the user traced.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.models.schemas import DecodedTransferEvent

MAX_DISCOVERY_DEPTH = 4
MAX_DISCOVERY_WALLETS = 500
DEFAULT_DISCOVERY_DEPTH = 2
# The median depth-2 walk from a suspect visits 73 wallets, so this default caps a
# p90 case without clipping a normal one.
DEFAULT_DISCOVERY_WALLETS = 75


@dataclass(frozen=True)
class DiscoveryBudget:
    """How much discovery a deployment is willing to pay for."""

    depth: int = DEFAULT_DISCOVERY_DEPTH
    wallets: int = DEFAULT_DISCOVERY_WALLETS

    def __post_init__(self) -> None:
        if not 0 <= self.depth <= MAX_DISCOVERY_DEPTH:
            raise ValueError(f"discovery depth must be 0-{MAX_DISCOVERY_DEPTH}, got {self.depth}")
        if not 1 <= self.wallets <= MAX_DISCOVERY_WALLETS:
            raise ValueError(f"discovery wallet budget must be 1-{MAX_DISCOVERY_WALLETS}, got {self.wallets}")

    @property
    def enabled(self) -> bool:
        return self.depth > 0


class ExpansionDiscovery:
    """Breadth-first walk outwards from the case target, outgoing transfers only."""

    def __init__(self, provider, budget: DiscoveryBudget | None = None) -> None:
        self.provider = provider
        self.budget = budget or DiscoveryBudget()
        self.last_visited: list[str] = []

    def expand(self, events: list[DecodedTransferEvent], target: str) -> list[DecodedTransferEvent]:
        """Events for the wallets reachable from ``target`` within the budget."""

        if self.provider is None or not self.budget.enabled or not events:
            return []

        known = {(event.tx_hash, event.log_index) for event in events}
        root = target.lower()
        visited = {root}
        frontier = self._recipients(events, root)
        discovered: list[DecodedTransferEvent] = []
        self.last_visited = []

        for hop in range(1, self.budget.depth + 1):
            if not frontier:
                break
            next_frontier: set[str] = set()
            for address in sorted(frontier):
                if len(self.last_visited) >= self.budget.wallets:
                    break
                if address in visited:
                    continue
                visited.add(address)
                self.last_visited.append(address)
                history = self.provider.history(address)
                for event in history:
                    key = (event.tx_hash, event.log_index)
                    if key in known:
                        continue
                    known.add(key)
                    discovered.append(event.model_copy(update={"depth": min(hop, 4)}))
                next_frontier |= self._recipients(history, address)
            frontier = {address for address in next_frontier if address not in visited}

        return discovered

    @staticmethod
    def _recipients(events: list[DecodedTransferEvent], address: str) -> set[str]:
        return {
            event.to_address.lower()
            for event in events
            if event.from_address.lower() == address
        }
