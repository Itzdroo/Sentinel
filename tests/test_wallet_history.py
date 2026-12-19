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


# --- Alchemy as the first history provider ---------------------------------

ALCHEMY_URL = "https://eth-mainnet.g.alchemy.com/v2/not-a-real-key"


def alchemy_transfer(**overrides) -> dict:
    row = {
        "blockNum": "0x" + format(19_000_000, "x"),
        "uniqueId": "0x" + "a" * 64 + ":7",
        "hash": "0x" + "a" * 64,
        "from": "0x" + "1" * 40,
        "to": "0x" + "2" * 40,
        "value": 1.5,
        "asset": "USDT",
        "category": "erc20",
        "rawContract": {"value": "0x16e360", "address": "0x" + "d" * 40, "decimal": "0x6"},
        "metadata": {"blockTimestamp": "2024-01-01T00:00:00.000Z"},
    }
    row.update(overrides)
    return row


def test_alchemy_row_keeps_the_log_index_and_the_raw_value() -> None:
    from app.services.wallet_history import _alchemy_row, to_event

    mapped = _alchemy_row(alchemy_transfer())
    assert mapped is not None
    assert mapped["log_index"] == 7
    assert mapped["total"]["value"] == str(1_500_000)
    assert mapped["token"]["decimals"] == 6
    event_row = to_event(mapped)
    assert event_row is not None
    assert event_row.tx_hash == "0x" + "a" * 64
    assert event_row.value_raw == 1_500_000
    assert event_row.amount == 1.5
    assert event_row.token_symbol == "USDT"
    assert event_row.block_number == 19_000_000
    assert event_row.block_timestamp == 1_704_067_200


def test_a_transfer_without_a_numeric_index_still_gets_a_stable_one() -> None:
    from app.services.wallet_history import _alchemy_row

    first = _alchemy_row(alchemy_transfer(uniqueId="0x" + "a" * 64 + ":external"))
    second = _alchemy_row(alchemy_transfer(uniqueId="0x" + "a" * 64 + ":external"))
    assert first is not None and second is not None
    assert first["log_index"] == second["log_index"]
    # Two transfers in one transaction must not share an index.
    other = _alchemy_row(
        alchemy_transfer(uniqueId="0x" + "a" * 64 + ":external", rawContract={"value": "0x1", "address": "0x" + "d" * 40, "decimal": "0x6"})
    )
    assert other is not None and other["log_index"] != first["log_index"]


def test_alchemy_is_tried_first_and_the_row_says_so(tmp_path: Path) -> None:
    from app.services.wallet_history import ALCHEMY_SOURCE, HistoryFetch

    blockscout_calls: list[str] = []

    def blockscout(address: str, pages: int, base_url: str | None = None) -> list[dict]:
        blockscout_calls.append(address)
        return []

    def alchemy(address: str, pages: int, *, rpc_url: str, timeout: float = 20.0) -> HistoryFetch:
        assert rpc_url == ALCHEMY_URL
        assert pages == 2
        return HistoryFetch(rows=[], source=ALCHEMY_SOURCE)

    provider = WalletHistoryProvider(
        WalletHistoryCache(tmp_path / "history.db"),
        budget=HistoryBudget(pages=2),
        fetcher=blockscout,
        alchemy_rpc_url=ALCHEMY_URL,
        alchemy_fetcher=alchemy,
    )
    history = provider.history_with_source("0xabc")
    assert history.source == ALCHEMY_SOURCE
    assert history.status == "complete"
    assert blockscout_calls == []


def test_a_wallet_alchemy_cannot_read_falls_back_marked_not_censored(tmp_path: Path) -> None:
    from app.services.wallet_history import ALCHEMY_SOURCE, BLOCKSCOUT_SOURCE, HistoryFetch

    row = {
        "block_number": 19_000_000,
        "log_index": 1,
        "timestamp": "2024-01-01T00:00:00.000000Z",
        "transaction_hash": "0x" + "b" * 64,
        "from": {"hash": "0x" + "1" * 40},
        "to": {"hash": "0x" + "2" * 40},
        "total": {"value": "1500000"},
        "token": {"address_hash": "0x" + "d" * 40, "symbol": "USDT", "decimals": 6},
    }

    def alchemy(address: str, pages: int, *, rpc_url: str, timeout: float = 20.0) -> HistoryFetch:
        return HistoryFetch(rows=[], source=ALCHEMY_SOURCE, status="rate_limited")

    provider = WalletHistoryProvider(
        WalletHistoryCache(tmp_path / "history.db"),
        budget=HistoryBudget(pages=2),
        fetcher=lambda address, pages, base_url=None: [row],
        alchemy_rpc_url=ALCHEMY_URL,
        alchemy_fetcher=alchemy,
    )
    history = provider.history_with_source("0xabc")
    assert history.source == BLOCKSCOUT_SOURCE
    assert history.status == "rate_limited"
    assert len(history.events) == 1
    # The cache keeps the fallback and its reason, so a second trace says the same.
    again = provider.history_with_source("0xabc")
    assert again.source == BLOCKSCOUT_SOURCE
    assert again.status == "rate_limited"
    assert len(again.events) == 1


def test_a_non_alchemy_rpc_url_is_never_asked_for_history(tmp_path: Path) -> None:
    from app.services.wallet_history import BLOCKSCOUT_SOURCE, HistoryFetch

    asked: list[str] = []

    def alchemy(address: str, pages: int, *, rpc_url: str, timeout: float = 20.0) -> HistoryFetch:
        asked.append(address)
        return HistoryFetch(rows=[], source="alchemy:eth")

    provider = WalletHistoryProvider(
        WalletHistoryCache(tmp_path / "history.db"),
        budget=HistoryBudget(pages=2),
        fetcher=lambda address, pages, base_url=None: [],
        alchemy_rpc_url="http://localhost:8545",
        alchemy_fetcher=alchemy,
    )
    history = provider.history_with_source("0xabc")
    assert history.source == BLOCKSCOUT_SOURCE
    assert asked == []


def test_alchemy_pages_until_the_page_key_runs_out(tmp_path: Path, monkeypatch) -> None:
    from app.services import wallet_history as module

    pages_seen: list[dict] = []

    def fake_call(rpc_url: str, payload: dict, timeout: float) -> dict:
        call = payload["params"][0]
        pages_seen.append(call)
        if "pageKey" in call:
            return {"result": {"transfers": [alchemy_transfer(uniqueId="0x" + "c" * 64 + ":2")]}}
        return {
            "result": {
                "transfers": [alchemy_transfer()],
                "pageKey": "next",
            }
        }

    monkeypatch.setattr(module, "_rpc_call", fake_call)
    result = module.fetch_alchemy_history("0xabc", 3, rpc_url=ALCHEMY_URL)
    assert result.status == "complete"
    # Two directions, two pages each: sent and received.
    assert len(pages_seen) == 4
    assert len(result.rows) == 4
    assert {row["log_index"] for row in result.rows} == {7, 2}


def test_alchemy_reports_a_page_cap_rather_than_pretending_it_finished(tmp_path: Path, monkeypatch) -> None:
    from app.services import wallet_history as module

    monkeypatch.setattr(
        module,
        "_rpc_call",
        lambda rpc_url, payload, timeout: {"result": {"transfers": [alchemy_transfer()], "pageKey": "more"}},
    )
    result = module.fetch_alchemy_history("0xabc", 2, rpc_url=ALCHEMY_URL)
    assert result.status == "page_cap"
    assert len(result.rows) == 4


def test_a_cache_written_before_providers_had_a_name_still_reads(tmp_path: Path) -> None:
    import sqlite3

    from app.services.wallet_history import BLOCKSCOUT_SOURCE

    db = tmp_path / "history.db"
    connection = sqlite3.connect(db)
    connection.execute(
        "create table wallet_history (address text not null, chain text not null, pages integer not null, "
        "events_json text not null, fetched_at integer not null, primary key (address, chain, pages))"
    )
    connection.execute(
        "insert into wallet_history values (?, ?, ?, ?, ?)",
        ("0xabc", "ethereum", 2, "[]", 2_000_000_000),
    )
    connection.commit()
    connection.close()
    cache = WalletHistoryCache(db)
    cached = cache.get("0xabc", "ethereum", 2)
    assert cached is not None
    rows, source, status = cached
    assert rows == []
    assert source == BLOCKSCOUT_SOURCE
    assert status == "complete"


# --- the Alchemy page budget and the provider-keyed cache -------------------

def blockscout_row(marker: str) -> dict:
    return {
        "block_number": 19_000_000,
        "log_index": 1,
        "timestamp": "2024-01-01T00:00:00.000000Z",
        "transaction_hash": "0x" + marker * 64,
        "from": {"hash": "0x" + "1" * 40},
        "to": {"hash": "0x" + "2" * 40},
        "total": {"value": "1500000"},
        "token": {"address_hash": "0x" + "d" * 40, "symbol": "USDT", "decimals": 6},
    }


def test_alchemy_has_its_own_page_depth(tmp_path: Path) -> None:
    from app.services.wallet_history import ALCHEMY_SOURCE, HistoryFetch

    seen: list[int] = []

    def alchemy(address: str, pages: int, *, rpc_url: str, timeout: float = 20.0) -> HistoryFetch:
        seen.append(pages)
        return HistoryFetch(rows=[], source=ALCHEMY_SOURCE)

    provider = WalletHistoryProvider(
        WalletHistoryCache(tmp_path / "history.db"),
        budget=HistoryBudget(pages=2),
        fetcher=lambda address, pages, base_url=None: [],
        alchemy_rpc_url=ALCHEMY_URL,
        alchemy_fetcher=alchemy,
        alchemy_pages=5,
    )
    provider.history_with_source("0xabc")
    assert seen == [5]
    assert provider.alchemy_depth() == 5
    # Blockscout's own depth is untouched.
    assert provider.budget.pages == 2


def test_alchemy_pages_are_bounded(tmp_path: Path) -> None:
    from app.services.wallet_history import MAX_ALCHEMY_PAGES

    for bad in (0, MAX_ALCHEMY_PAGES + 1):
        with pytest.raises(ValueError):
            WalletHistoryProvider(
                WalletHistoryCache(tmp_path / f"history{bad}.db"),
                budget=HistoryBudget(pages=2),
                alchemy_pages=bad,
            )


def test_the_cache_keeps_the_two_providers_apart(tmp_path: Path) -> None:
    """A Blockscout entry must not answer for an Alchemy read.

    Otherwise flipping the provider would serve the old source's histories for
    the whole TTL, and a comparison would measure one provider twice.
    """

    from app.services.wallet_history import ALCHEMY_SOURCE, BLOCKSCOUT_SOURCE, HistoryFetch

    cache = WalletHistoryCache(tmp_path / "history.db")
    plain = WalletHistoryProvider(
        cache,
        budget=HistoryBudget(pages=2),
        fetcher=lambda address, pages, base_url=None: [blockscout_row("b")],
    )
    first = plain.history_with_source("0xabc")
    assert first.source == BLOCKSCOUT_SOURCE
    assert len(first.events) == 1

    asked: list[str] = []

    def alchemy(address: str, pages: int, *, rpc_url: str, timeout: float = 20.0) -> HistoryFetch:
        asked.append(address)
        return HistoryFetch(rows=[], source=ALCHEMY_SOURCE)

    widened = WalletHistoryProvider(
        cache,
        budget=HistoryBudget(pages=2),
        fetcher=lambda address, pages, base_url=None: [blockscout_row("c")],
        alchemy_rpc_url=ALCHEMY_URL,
        alchemy_fetcher=alchemy,
        alchemy_pages=2,
    )
    second = widened.history_with_source("0xabc")
    assert asked == ["0xabc"], "the Blockscout entry answered an Alchemy read"
    assert second.source == ALCHEMY_SOURCE
    assert cache.count() == 2


def test_the_fallback_asks_blockscout_with_its_own_endpoint(tmp_path: Path) -> None:
    from app.services.wallet_history import (
        ALCHEMY_SOURCE,
        BLOCKSCOUT_BASE,
        BLOCKSCOUT_SOURCE,
        HistoryFetch,
    )

    seen: list[tuple] = []

    def blockscout(address: str, pages: int, base_url: str | None = None) -> list[dict]:
        seen.append((address, pages, base_url))
        return [blockscout_row("d")]

    provider = WalletHistoryProvider(
        WalletHistoryCache(tmp_path / "history.db"),
        budget=HistoryBudget(pages=2),
        fetcher=blockscout,
        alchemy_rpc_url=ALCHEMY_URL,
        alchemy_fetcher=lambda address, pages, *, rpc_url, timeout=20.0: HistoryFetch(
            rows=[], source=ALCHEMY_SOURCE, status="rate_limited"
        ),
        alchemy_pages=6,
    )
    history = provider.history_with_source("0xabc")
    assert history.source == BLOCKSCOUT_SOURCE
    # The fallback is a Blockscout read at Blockscout's depth, not Alchemy's.
    assert seen == [("0xabc", 2, BLOCKSCOUT_BASE)]
    # A wallet widened through the fallback is cached under the provider that
    # was asked, so the next trace does not spend the calls again.
    assert provider.history_with_source("0xabc").source == BLOCKSCOUT_SOURCE
    assert len(seen) == 1
