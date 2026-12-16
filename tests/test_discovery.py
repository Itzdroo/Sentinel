from __future__ import annotations

from pathlib import Path

import pytest

from app.models.schemas import DecodedTransferEvent
from app.services.discovery import DiscoveryBudget, ExpansionDiscovery
from app.services.wallet_history import HistoryBudget, WalletHistoryCache, WalletHistoryProvider

VICTIM = "0x" + "1" * 40
HOP = "0x" + "2" * 40
LEAF = "0x" + "3" * 40
FAR = "0x" + "4" * 40
TOKEN = "0x" + "d" * 40


def event(sender: str, recipient: str, amount: float, block: int) -> DecodedTransferEvent:
    return DecodedTransferEvent(
        contract_address=TOKEN,
        event_type="erc20_transfer",
        asset_standard="ERC20",
        from_address=sender,
        to_address=recipient,
        value_raw=int(amount * 10**6),
        amount=amount,
        token_symbol="USDT",
        decimals=6,
        block_number=block,
        block_timestamp=1_700_000_000 + block,
        tx_hash=f"0x{block:064x}",
        log_index=0,
    )


class StubProvider:
    def __init__(self, extra: dict[str, list[DecodedTransferEvent]]) -> None:
        self.extra = {address.lower(): events for address, events in extra.items()}
        self.asked: list[str] = []

    def history(self, address: str, chain: str = "ethereum") -> list[DecodedTransferEvent]:
        self.asked.append(address.lower())
        return self.extra.get(address.lower(), [])


def test_budget_bounds() -> None:
    assert DiscoveryBudget(depth=0).enabled is False
    assert DiscoveryBudget(depth=2).enabled is True
    with pytest.raises(ValueError):
        DiscoveryBudget(depth=9)
    with pytest.raises(ValueError):
        DiscoveryBudget(wallets=0)
    with pytest.raises(ValueError):
        DiscoveryBudget(wallets=10_000)


def test_disabled_budget_never_fetches() -> None:
    provider = StubProvider({})
    discovery = ExpansionDiscovery(provider, DiscoveryBudget(depth=0))
    assert discovery.expand([event(VICTIM, HOP, 10.0, 1)], VICTIM) == []
    assert provider.asked == []


def test_expansion_walks_outwards_and_respects_the_wallet_budget() -> None:
    case = [event(VICTIM, HOP, 100.0, 1)]
    provider = StubProvider(
        {
            HOP: [event(HOP, LEAF, 90.0, 2), event(HOP, FAR, 5.0, 3)],
            LEAF: [event(LEAF, "0x" + "9" * 40, 80.0, 4)],
            FAR: [event(FAR, "0x" + "8" * 40, 4.0, 5)],
        }
    )
    discovery = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=2))
    found = discovery.expand(case, VICTIM)

    # The root's own transfer is case evidence, never a discovery.
    assert all(item.tx_hash != case[0].tx_hash for item in found)
    # Breadth-first and capped: the hop is fetched, then the first of its recipients
    # in address order, and the walk stops at the wallet budget.
    assert provider.asked == [HOP, LEAF]
    assert discovery.last_visited == [HOP, LEAF]
    # Both of the hop's recipients are discovered, whether or not their own
    # histories were fetched, because the hop's transfers name them.
    assert {LEAF, FAR} <= {item.to_address.lower() for item in found}


def test_expansion_reuses_the_history_cache(tmp_path: Path) -> None:
    calls: list[str] = []

    def fetcher(address: str, pages: int) -> list[dict]:
        calls.append(address)
        return []

    provider = WalletHistoryProvider(
        WalletHistoryCache(tmp_path / "history.db"),
        budget=HistoryBudget(pages=2),
        fetcher=fetcher,
    )
    discovery = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10))
    case = [event(VICTIM, HOP, 10.0, 1)]
    discovery.expand(case, VICTIM)
    first = list(calls)
    discovery.expand(case, VICTIM)
    assert calls == first, "a second walk inside the TTL must not refetch"


def test_engine_ranks_a_wallet_the_trace_never_touched() -> None:
    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MlRiskEngine

    case = [event(VICTIM, HOP, 100.0, 1)]
    graph = GraphConstructionFactory().build(case, max_depth=1)
    engine = MlRiskEngine()

    traced = engine.assess(graph, case, [], target=VICTIM, profile="defi_audit")
    assert traced is not None
    assert LEAF.lower() not in [row.address for row in traced.ranking]

    provider = StubProvider({HOP: [event(HOP, LEAF, 95.0, 2)]})
    discovery = ExpansionDiscovery(provider, DiscoveryBudget(depth=2, wallets=10))
    widened = engine.assess(
        graph, case, [], target=VICTIM, profile="defi_audit", discovery=discovery
    )
    assert widened is not None
    assert LEAF.lower() in [row.address for row in widened.ranking]
    # The case's own evidence is untouched: discovery adds to the ranking only.
    assert [row.address for row in traced.ranking] == [
        row.address for row in widened.ranking if row.address in {row.address for row in traced.ranking}
    ]
