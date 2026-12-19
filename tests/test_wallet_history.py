from __future__ import annotations

from pathlib import Path

import pytest

from app.models.schemas import DecodedTransferEvent
from app.services.wallet_history import (
    HistoryBudget,
    WalletHistoryCache,
    WalletHistoryProvider,
)


def event(sender: str, recipient: str, amount: float, block: int) -> DecodedTransferEvent:
    return DecodedTransferEvent(
        contract_address="0x" + "d" * 40,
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


def test_budget_is_bounded() -> None:
    assert HistoryBudget(pages=0).enabled is False
    assert HistoryBudget(pages=3).enabled is True
    with pytest.raises(ValueError):
        HistoryBudget(pages=99)


def test_provider_fetches_once_and_caches(tmp_path: Path) -> None:
    calls: list[str] = []

    def fetcher(address: str, pages: int) -> list[dict]:
        calls.append(address)
        return []

    cache = WalletHistoryCache(tmp_path / "history.db")
    provider = WalletHistoryProvider(cache, budget=HistoryBudget(pages=2), fetcher=fetcher)
    provider.history("0xabc")
    provider.history("0xabc")
    assert calls == ["0xabc"]
    assert cache.count() == 1


def test_disabled_budget_never_fetches(tmp_path: Path) -> None:
    calls: list[str] = []

    def fetcher(address: str, pages: int) -> list[dict]:
        calls.append(address)
        return []

    provider = WalletHistoryProvider(
        WalletHistoryCache(tmp_path / "history.db"), budget=HistoryBudget(pages=0), fetcher=fetcher
    )
    assert provider.history("0xabc") == []
    assert calls == []


def test_rows_convert_to_events() -> None:
    row = {
        "block_number": 19_000_000,
        "log_index": 3,
        "timestamp": "2024-01-01T00:00:00.000000Z",
        "transaction_hash": "0x" + "a" * 64,
        "from": {"hash": "0x" + "1" * 40},
        "to": {"hash": "0x" + "2" * 40},
        "total": {"value": "1500000"},
        "token": {"address_hash": "0x" + "d" * 40, "symbol": "USDT", "decimals": 6},
    }
    from app.services.wallet_history import to_event

    parsed = to_event(row)
    assert parsed is not None
    assert parsed.amount == pytest.approx(1.5)
    assert parsed.block_number == 19_000_000
    assert parsed.block_timestamp == 1_704_067_200


class StubProvider:
    """Stands in for the fetch layer: a fixed history per address."""

    def __init__(self, extra: dict[str, list[DecodedTransferEvent]]) -> None:
        self.extra = extra
        self.asked: list[str] = []

    def history(self, address: str) -> list[DecodedTransferEvent]:
        self.asked.append(address)
        return self.extra.get(address.lower(), [])


VICTIM = "0x" + "1" * 40
HOP = "0x" + "2" * 40
LEAF = "0x" + "3" * 40


def _peeling_case() -> list[DecodedTransferEvent]:
    return [event(VICTIM, HOP, 100.0, 100), event(HOP, LEAF, 95.0, 101)]


def test_engine_scores_the_widened_profile_when_history_is_available() -> None:
    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MlRiskEngine

    case = _peeling_case()
    graph = GraphConstructionFactory().build(case, max_depth=1)
    engine = MlRiskEngine()
    narrow = engine.assess(graph, case, [], target=VICTIM, profile="defi_audit")
    assert narrow is not None

    history = [event(LEAF, "0x" + f"{i:040x}", 1.0, 50 + i) for i in range(1, 9)]
    widened = engine.assess(
        graph, case, [], target=VICTIM, profile="defi_audit",
        history_provider=StubProvider({LEAF: history}),
    )
    assert widened is not None

    before = {row.address: row for row in narrow.ranking}
    after = {row.address: row for row in widened.ranking}
    assert LEAF.lower() in before and LEAF.lower() in after
    assert after[LEAF.lower()].score != before[LEAF.lower()].score


def test_engine_asks_for_history_only_for_wallets_it_can_rank() -> None:
    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MlRiskEngine

    case = _peeling_case()
    provider = StubProvider({})
    MlRiskEngine().assess(
        GraphConstructionFactory().build(case, max_depth=1),
        case,
        [],
        target=VICTIM,
        profile="defi_audit",
        history_provider=provider,
    )
    # The exit hop is reported at the top of the assessment, never ranked, so it is not worth a fetch.
    # In an audit profile the root is ranked and therefore is worth one.
    assert HOP.lower() not in provider.asked
    assert sorted(provider.asked) == sorted([VICTIM.lower(), LEAF.lower()])


def test_overlapping_history_is_not_counted_twice() -> None:
    """A wallet's fetched history overlaps the case window, and the overlap is one transfer.

    The provider returns the wallet's recent transfers, so some of them are the
    transfers the case already has. Feeding both in without dedupe counts them
    twice, which inflates the activity features and moves the score, so a
    provider that returns exactly the case transfers must leave every score
    unchanged.
    """

    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MlRiskEngine

    case = _peeling_case()
    graph = GraphConstructionFactory().build(case, max_depth=1)
    engine = MlRiskEngine()
    baseline = engine.assess(graph, case, [], target=VICTIM, profile="defi_audit")
    assert baseline is not None

    overlapping = {LEAF: [case[1]], VICTIM: [case[0]]}
    widened = engine.assess(
        graph,
        case,
        [],
        target=VICTIM,
        profile="defi_audit",
        history_provider=StubProvider(overlapping),
    )
    assert widened is not None

    before = {row.address: row.score for row in baseline.ranking}
    after = {row.address: row.score for row in widened.ranking}
    assert after == before
