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
