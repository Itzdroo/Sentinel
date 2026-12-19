from __future__ import annotations

import pytest

from app.models.schemas import DecodedTransferEvent
from app.services.conservation import (
    build_conservation,
    dominant_token,
    wallet_flows,
    wallets_needing_opening_balance,
)

USDT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
ROOT = "TVvKwC3N8WVenMRjg7Wnx72rVaxsAkFXCe"
HUB = "TQwTswa4rQ4noJQtEdxCrZAAxKHFvBw5Bi"
LEAF = "TU4vEruvZwLLkSfV9bNw12EJTPvNr7Pvaa"
SRC = "TB37WWozkkenGVYWD7Do2N5WT2CedqDktJ"


class Point:
    """Stands in for TronClient's BalancePoint."""

    def __init__(self, balance: float, method: str = "derived_from_live", complete: bool = True, note: str = "") -> None:
        self.balance = balance
        self.method = method
        self.complete = complete
        self.note = note


def event(frm: str, to: str, amount: float, *, block: int = 1, log_index: int = 0, symbol: str = "USDT") -> DecodedTransferEvent:
    return DecodedTransferEvent(
        contract_address=USDT,
        event_type="trc20_transfer",
        asset_standard="TRC20",
        from_address=frm,
        to_address=to,
        value_raw=int(amount * 10**6),
        amount=amount,
        token_symbol=symbol,
        decimals=6,
        block_number=block,
        block_timestamp=1_796_000_000 + block * 3,
        tx_hash="0x" + f"{block:02x}".rjust(64, "0"),
        log_index=log_index,
    )


def test_a_wallet_that_held_a_balance_conserves_once_it_is_read() -> None:
    """The 604% reading: outflow against visible inflow only, then with the balance."""

    events = [event(SRC, ROOT, 500.0), event(ROOT, HUB, 100.0), event(HUB, LEAF, 604.0)]
    flows = wallet_flows(events)
    assert HUB in wallets_needing_opening_balance(flows)

    blind = build_conservation(events)
    hub = next(wallet for wallet in blind.wallets if wallet.address == HUB)
    assert hub.opening_balance is None
    assert hub.balance_method == "not_available"
    assert hub.outflow_ratio == pytest.approx(6.04)
    assert blind.wallets_needing_opening_balance == len(wallets_needing_opening_balance(flows))
    assert blind.conserving_wallets == 0, "nothing conserves until the balance is read"

    seen = build_conservation(events, balances={HUB: Point(1_000.0)})
    hub = next(wallet for wallet in seen.wallets if wallet.address == HUB)
    assert hub.opening_balance == pytest.approx(1_000.0)
    assert hub.outflow_ratio == pytest.approx(604.0 / 1_100.0)
    assert hub.retained == pytest.approx(100.0 - 604.0)
    assert seen.conserving_wallets == 1
    assert seen.unexplained_wallets == []


def test_a_wallet_that_still_does_not_conserve_is_named() -> None:
    events = [event(ROOT, HUB, 100.0), event(HUB, LEAF, 604.0)]
    report = build_conservation(events, balances={HUB: Point(0.0)})
    assert report.unexplained_wallets == [HUB]


def test_closing_balance_is_derived_only_when_the_window_reaches_the_head() -> None:
    events = [event(ROOT, HUB, 100.0), event(HUB, LEAF, 40.0)]
    at_head = build_conservation(events, balances={HUB: Point(10.0)}, window_ends_at_head=True)
    hub = next(wallet for wallet in at_head.wallets if wallet.address == HUB)
    assert hub.closing_balance == pytest.approx(70.0)
    assert hub.retained == pytest.approx(60.0)

    short = build_conservation(events, balances={HUB: Point(10.0)}, window_ends_at_head=False)
    hub = next(wallet for wallet in short.wallets if wallet.address == HUB)
    assert hub.closing_balance is None, "a window that stops short of the head cannot claim a closing balance"


def test_a_truncated_transfer_list_marks_the_wallet_incomplete() -> None:
    events = [event(ROOT, HUB, 100.0), event(HUB, LEAF, 40.0)]
    report = build_conservation(events, balances={HUB: Point(10.0)}, incomplete_wallets={HUB})
    hub = next(wallet for wallet in report.wallets if wallet.address == HUB)
    assert hub.complete is False
    assert "truncated" in (hub.note or "")


def test_a_spam_token_cannot_become_the_dominant_token() -> None:
    """One airdropped token with an absurd nominal amount must not win."""

    events = [
        event(ROOT, HUB, 1_000.0, symbol="USDT"),
        event(HUB, LEAF, 900.0, symbol="USDT"),
        event(ROOT, LEAF, 250.0, symbol="USDT"),
        event(ROOT, HUB, 1e15, symbol="SPAM"),
    ]
    assert dominant_token(events) == "USDT"


def test_conservation_covers_the_dominant_token_only() -> None:
    events = [
        event(ROOT, HUB, 1_000.0, symbol="USDT"),
        event(ROOT, HUB, 5.0, symbol="WTRX"),
    ]
    assert dominant_token(events) == "USDT"
    flows = wallet_flows(events, token_symbol="USDT")
    assert flows[HUB].inflow == pytest.approx(1_000.0)
    report = build_conservation(events)
    assert report.token_symbol == "USDT"
    assert all(wallet.token_symbol == "USDT" for wallet in report.wallets)
