from __future__ import annotations

import pytest

from app.core.addressing import hex20_to_tron_address
from app.core.config import Settings
from app.services.tron_client import TronClient

USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
VICTIM = "TVvKwC3N8WVenMRjg7Wnx72rVaxsAkFXCe"
HOP = "TQwTswa4rQ4noJQtEdxCrZAAxKHFvBw5Bi"
HUB = hex20_to_tron_address("0x" + "11" * 20)
LEAF = hex20_to_tron_address("0x" + "22" * 20)
SLOT_OFFSET = 510_224_926


class StubResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status

    def json(self) -> dict:
        return self._payload


class StubSession:
    """TRON endpoints, with optional pagination and a TRC-20 balance."""

    def __init__(
        self,
        transfers: list[dict],
        *,
        head: int = 2000,
        page_size: int = 200,
        paginate: bool = False,
        balance_raw: int | None = None,
    ) -> None:
        self.transfers = transfers
        self.head = head
        self.page_size = page_size
        self.paginate = paginate
        self.balance_raw = balance_raw
        self.requests: list[tuple[str, dict]] = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):  # noqa: A002
        self.requests.append((url, params or {}))
        if url.endswith("/wallet/getnowblock"):
            return StubResponse(
                {"block_header": {"raw_data": {"number": self.head, "timestamp": (self.head + SLOT_OFFSET) * 3000}}}
            )
        if url.endswith("/wallet/getblockbynum"):
            number = int((json or {}).get("num", 0))
            return StubResponse(
                {"block_header": {"raw_data": {"number": number, "timestamp": (number + SLOT_OFFSET) * 3000}}}
            )
        if url.endswith("/wallet/triggerconstantcontract"):
            selector = str((json or {}).get("function_selector", ""))
            if selector == "symbol()":
                body = format(32, "064x") + format(4, "064x") + "55534454".ljust(64, "0")
                return StubResponse({"constant_result": [body]})
            if selector == "decimals()":
                return StubResponse({"constant_result": [format(6, "064x")]})
            if selector == "balanceOf(address)":
                return StubResponse({"constant_result": [format(self.balance_raw or 0, "064x")]})
            return StubResponse({"constant_result": []})
        if "/transactions/trc20" in url:
            start = 0
            if params and "fingerprint" in params:
                start = int(params["fingerprint"])
            page = self.transfers[start : start + self.page_size]
            meta: dict = {"page_size": len(page)}
            if self.paginate and start + self.page_size < len(self.transfers):
                meta["links"] = {"next": f"https://tron.example/v1/accounts/x/transactions/trc20?fingerprint={start + self.page_size}"}
            return StubResponse({"data": page, "meta": meta})
        raise AssertionError(f"unexpected url {url}")


def transfer(sender: str, recipient: str, value: int, block: int, tx: str) -> dict:
    return {
        "block_timestamp": (block + SLOT_OFFSET) * 3000,
        "from": sender,
        "to": recipient,
        "type": "Transfer",
        "value": str(value),
        "transaction_id": tx,
        "token_info": {"address": USDT_CONTRACT, "decimals": 6, "name": "Tether USD", "symbol": "USDT"},
    }


def build_client(session: StubSession, **overrides) -> TronClient:
    settings = Settings(**overrides)
    return TronClient(settings, api_url="https://tron.example", session=session)


# -- the row cap keeps the biggest transfers ---------------------------


def test_row_cap_keeps_the_largest_transfer_instead_of_the_earliest() -> None:
    """The failure this fixes: a 191,509 USDT exit hidden behind dust."""

    dust = [transfer(VICTIM, HOP, 1_000_000, 1000 + index, tx=f"{index:02x}" * 32) for index in range(50)]
    big = transfer(VICTIM, HUB, 191_509_000_000, 1900, tx="ff" * 32)
    session = StubSession(dust + [big], head=2000)
    client = build_client(session, tron_max_rows_per_address=10)

    logs = client.get_transfer_logs_for_participant(VICTIM, 900, 2000)

    assert len(logs) == 10
    assert any(int(log["data"], 16) == 191_509_000_000 for log in logs), "the biggest exit must survive the cap"
    truncations = client.take_truncations()
    assert len(truncations) == 1
    record = truncations[0]
    assert record.reason == "value_cap"
    assert record.total_rows == 51 and record.kept_rows == 10 and record.dropped_rows == 41
    assert record.dropped_value == pytest.approx(41.0)
    assert record.token_symbol == "USDT"


def test_truncation_is_reported_not_silent() -> None:
    rows = [transfer(VICTIM, HOP, 1_000_000, 1000 + index, tx=f"{index:02x}" * 32) for index in range(20)]
    client = build_client(StubSession(rows), tron_max_rows_per_address=5)
    client.get_transfer_logs_for_participant(VICTIM, 900, 2000)
    warnings = client.take_warnings()
    assert any("kept the largest 5" in warning and "dropped 15" in warning for warning in warnings)


def test_page_budget_is_reported_as_incomplete() -> None:
    rows = [transfer(VICTIM, HOP, 1_000_000, 1000 + index, tx=f"{index:02x}" * 32) for index in range(30)]
    session = StubSession(rows, page_size=5, paginate=True)
    client = build_client(session, tron_max_pages_per_address=2, tron_max_rows_per_address=1000)

    logs = client.get_transfer_logs_for_participant(VICTIM, 900, 2000)

    assert len(logs) == 10, "two pages of five"
    records = client.take_truncations()
    assert [record.reason for record in records] == ["page_budget"]
    assert any("incomplete" in warning for warning in client.take_warnings())


# -- balance at window start -------------------------------------------


def test_balance_at_block_derives_the_opening_balance() -> None:
    """Live balance minus everything that moved since the block."""

    rows = [
        transfer(HOP, VICTIM, 700_000_000, 1500, tx="aa" * 32),
        transfer(VICTIM, HUB, 700_000_000, 1600, tx="bb" * 32),
    ]
    session = StubSession(rows, head=2000, balance_raw=2_300_280_000)
    client = build_client(session)

    point = client.balance_at_block(VICTIM, USDT_CONTRACT, 1400)

    assert point is not None
    assert point.method == "derived_from_live"
    assert point.complete is True
    # 2,300.28 now, 700.00 in and 700.00 out since block 1400, so it opened at 2,300.28.
    assert point.balance == pytest.approx(2_300.28)


def test_balance_at_block_reads_live_at_the_head() -> None:
    session = StubSession([], head=2000, balance_raw=1_500_000)
    client = build_client(session)
    point = client.balance_at_block(VICTIM, USDT_CONTRACT, 2000)
    assert point is not None and point.method == "live" and point.balance == pytest.approx(1.5)


def test_balance_of_is_called_with_the_holder_as_argument() -> None:
    session = StubSession([], head=2000, balance_raw=42_000_000)
    client = build_client(session)
    assert client.token_balance(VICTIM, USDT_CONTRACT) == pytest.approx(42.0)
    calls = [params for url, params in session.requests if url.endswith("triggerconstantcontract")]
    assert calls, "the client must make a constant call"


def test_truncated_history_marks_the_balance_incomplete() -> None:
    rows = [transfer(HOP, VICTIM, 1_000_000, 1500 + index, tx=f"{index:02x}" * 32) for index in range(20)]
    session = StubSession(rows, head=2000, balance_raw=1_000_000_000)
    client = build_client(session, tron_max_rows_per_address=5)

    point = client.balance_at_block(VICTIM, USDT_CONTRACT, 1400)

    assert point is not None and point.complete is False
    assert "truncated" in point.note


def test_contract_filter_is_sent_to_the_endpoint_when_set() -> None:
    session = StubSession([transfer(VICTIM, HOP, 1_000_000, 1000, tx="aa" * 32)], head=2000)
    client = build_client(session, tron_contract_filter=USDT_CONTRACT)
    client.get_transfer_logs_for_participant(VICTIM, 900, 2000)
    calls = [params for url, params in session.requests if "/transactions/trc20" in url]
    assert calls and calls[0]["contract_address"] == USDT_CONTRACT


def test_contract_filter_is_absent_by_default() -> None:
    session = StubSession([transfer(VICTIM, HOP, 1_000_000, 1000, tx="aa" * 32)], head=2000)
    client = build_client(session)
    client.get_transfer_logs_for_participant(VICTIM, 900, 2000)
    calls = [params for url, params in session.requests if "/transactions/trc20" in url]
    assert calls and "contract_address" not in calls[0]
