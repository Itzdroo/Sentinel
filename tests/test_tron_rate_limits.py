"""A throttled TronGrid call must cost the right credits and must actually wait.

TronGrid bills per endpoint and rate-limits on credits per second: a TRC-20
transfer lookup is 200 credits and an unlisted call is 80, against 300 credits a
second for requests without a key. The client used to limit itself to five calls
a second whatever they cost, which is 1,000 credits a second of transfer lookups,
and it retried a 429 with a zero-length wait, so three retries landed inside the
same throttled second and the trace failed with "rate limit exceeded".

These tests pin the credit budget, the backoff, and the response shape TronGrid
documents for a throttle, including the 200-with-error-body variant that used to
read as an empty page.
"""

from __future__ import annotations

import pytest

from app.core.config import Settings
from app.core.exceptions import RpcQueryError
from app.services.backoff import CreditsPerSecondLimiter
from app.services.tron_client import TronClient


USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
VICTIM = "TVvKwC3N8WVenMRjg7Wnx72rVaxsAkFXCe"
HOP = "TQwTswa4rQ4noJQtEdxCrZAAxKHFvBw5Bi"


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class StubResponse:
    def __init__(self, payload: dict, status: int = 200, headers: dict | None = None) -> None:
        self._payload = payload
        self.status_code = status
        self.headers = headers or {}

    def json(self) -> dict:
        return self._payload


class ThrottlingSession:
    """Answers with whatever the test queues, then a normal transfer page."""

    def __init__(self, responses: list[StubResponse], rows: list[dict] | None = None) -> None:
        self.responses = list(responses)
        self.rows = rows or []
        self.calls: list[str] = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):  # noqa: A002
        self.calls.append(url)
        if self.responses:
            return self.responses.pop(0)
        if url.endswith("/wallet/getnowblock"):
            return StubResponse({"block_header": {"raw_data": {"number": 1000, "timestamp": 3_000_000}}})
        if url.endswith("/wallet/getblockbynum"):
            return StubResponse({"block_header": {"raw_data": {"number": 1000, "timestamp": 3_000_000}}})
        if "/transactions/trc20" in url:
            return StubResponse({"data": self.rows, "meta": {"page_size": len(self.rows)}})
        raise AssertionError(f"unexpected url {url}")


def test_credit_limiter_holds_a_second_to_its_budget() -> None:
    clock = FakeClock()
    limiter = CreditsPerSecondLimiter(300, clock=clock.clock, sleep=clock.sleep)
    limiter.wait(200)
    limiter.wait(200)
    assert clock.slept, "the second 200-credit call should have waited for room"
    assert clock.now >= 1.0, "400 credits were allowed inside one second"


def test_trc20_lookup_is_charged_200_credits() -> None:
    client = TronClient(Settings(), api_url="https://tron.example", session=ThrottlingSession([]))
    assert client._credit_cost("/v1/accounts/T.../transactions/trc20") == 200
    assert client._credit_cost("/wallet/getnowblock") == 80


def test_throttled_call_waits_before_retrying(monkeypatch) -> None:
    delays: list[float] = []
    monkeypatch.setattr("app.services.tron_client.time.sleep", lambda seconds: delays.append(seconds))
    throttled = StubResponse({"Error": "The key exceeds the frequency limit"}, status=429)
    session = ThrottlingSession([throttled, throttled])
    client = TronClient(Settings(), api_url="https://tron.example", session=session)
    client._request("get", "/v1/accounts/T.../transactions/trc20")
    assert len(delays) >= 2, "the client did not retry the throttled call"
    assert min(delays) >= 0.5, "a throttled call was retried without waiting"


def test_retry_after_header_is_honoured(monkeypatch) -> None:
    delays: list[float] = []
    monkeypatch.setattr("app.services.tron_client.time.sleep", lambda seconds: delays.append(seconds))
    throttled = StubResponse({"Error": "The key exceeds the frequency limit"}, status=429, headers={"Retry-After": "3"})
    client = TronClient(Settings(), api_url="https://tron.example", session=ThrottlingSession([throttled]))
    client._request("get", "/wallet/getnowblock")
    assert delays and delays[0] == pytest.approx(3.0)


def test_throttle_in_a_200_body_is_an_error_not_an_empty_page(monkeypatch) -> None:
    monkeypatch.setattr("app.services.tron_client.time.sleep", lambda seconds: None)
    body_throttle = {
        "success": False,
        "error": "The key exceeds the frequency limit",
        "statusCode": 429,
    }
    session = ThrottlingSession([StubResponse(body_throttle) for _ in range(5)])
    client = TronClient(Settings(), api_url="https://tron.example", session=session)
    with pytest.raises(RpcQueryError) as raised:
        client.get_transfer_logs_for_participant(VICTIM, 1, 2)
    assert "rate limit" in raised.value.message.lower()


def test_a_real_transfer_page_still_parses(monkeypatch) -> None:
    monkeypatch.setattr("app.services.tron_client.time.sleep", lambda seconds: None)
    rows = [
        {
            "block_timestamp": 3_000_000,
            "from": VICTIM,
            "to": HOP,
            "type": "Transfer",
            "value": "7220000",
            "transaction_id": "51" * 32,
            "token_info": {"address": USDT_CONTRACT, "decimals": 6, "symbol": "USDT"},
        }
    ]
    client = TronClient(Settings(), api_url="https://tron.example", session=ThrottlingSession([], rows))
    logs = client.get_transfer_logs_for_participant(VICTIM, 999, 1001)
    assert len(logs) == 1
