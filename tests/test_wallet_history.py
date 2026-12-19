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

    def fetcher(address: str, pages: int, base_url: str | None = None) -> list[dict]:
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

    def fetcher(address: str, pages: int, base_url: str | None = None) -> list[dict]:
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

    def __init__(
        self,
        extra: dict[str, list[DecodedTransferEvent]],
        *,
        chains: tuple[str, ...] = ("ethereum",),
    ) -> None:
        self.extra = extra
        self.asked: list[str] = []
        self.chains = chains
        self.asked_chains: list[str] = []

    def supports(self, chain: str) -> bool:
        return chain.lower() in self.chains

    def history(self, address: str, chain: str = "ethereum") -> list[DecodedTransferEvent]:
        self.asked.append(address)
        self.asked_chains.append(chain)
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

    # Without history the leaf is a bare receipt, so it is listed but not scored.
    # Fetching its history is exactly what turns it into a ranked wallet.
    before = {row.address: row for row in narrow.ranking}
    assert LEAF.lower() not in before
    assert LEAF.lower() in {row.address for row in narrow.recipients}
    after = {row.address: row for row in widened.ranking}
    assert LEAF.lower() in after
    assert LEAF.lower() not in {row.address for row in widened.recipients}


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


def test_provider_refuses_a_chain_it_cannot_read(tmp_path: Path) -> None:
    calls: list[str] = []

    def fetcher(address: str, pages: int, base_url: str | None = None) -> list[dict]:
        calls.append(address)
        return []

    provider = WalletHistoryProvider(WalletHistoryCache(tmp_path / "history.db"), fetcher=fetcher)
    assert provider.supports("ethereum") is True
    assert provider.supports("tron") is False
    assert provider.history("TXyz", "tron") == []
    assert calls == [], "a chain with no endpoint must not spend a request"


def test_disabled_budget_supports_nothing(tmp_path: Path) -> None:
    provider = WalletHistoryProvider(
        WalletHistoryCache(tmp_path / "history.db"), budget=HistoryBudget(pages=0)
    )
    assert provider.supports("ethereum") is False


def test_engine_marks_the_note_when_the_case_chain_cannot_be_widened() -> None:
    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MlRiskEngine

    case = _peeling_case()
    provider = StubProvider({}, chains=("ethereum",))
    assessment = MlRiskEngine().assess(
        GraphConstructionFactory().build(case, max_depth=1),
        case,
        [],
        target=VICTIM,
        profile="defi_audit",
        chain="tron",
        history_provider=provider,
    )
    assert assessment is not None
    assert provider.asked == [], "an unsupported chain must not be fetched at all"
    # The caveat belongs above the ranking, not at the end of the note: it says the
    # numbers under it mean less than they look, so it has to be read before them.
    assert assessment.window_only_note is not None
    assert "available on Ethereum only" in assessment.window_only_note
    assert "available on Ethereum only" not in assessment.note


def test_engine_spends_the_widening_budget_on_the_wallets_it_would_rank() -> None:
    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MlRiskEngine

    # A root paying eight leaves: nine wallets are eligible in an audit profile.
    leaves = ["0x" + f"{index:040x}" for index in range(10, 18)]
    case = [event(VICTIM, leaf, 10.0, 200 + index) for index, leaf in enumerate(leaves)]
    graph = GraphConstructionFactory().build(case, max_depth=1)
    provider = StubProvider({})
    MlRiskEngine().assess(
        graph, case, [], target=VICTIM, profile="defi_audit", history_provider=provider, widen_limit=3
    )
    assert len(provider.asked) == 3
    assert len(set(provider.asked)) == 3


def test_engine_widening_is_off_at_zero() -> None:
    from app.services.graph_builder import GraphConstructionFactory
    from app.services.ml.engine import MlRiskEngine

    case = _peeling_case()
    provider = StubProvider({LEAF: [event(LEAF, "0x" + "9" * 40, 1.0, 60)]})
    MlRiskEngine().assess(
        GraphConstructionFactory().build(case, max_depth=1),
        case,
        [],
        target=VICTIM,
        profile="defi_audit",
        history_provider=provider,
        widen_limit=0,
    )
    assert provider.asked == []
