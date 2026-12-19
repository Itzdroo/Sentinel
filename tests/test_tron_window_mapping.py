"""A block range must map to the chain's own timestamps, not to a head-anchored grid.

TRON timestamps sit on a 3-second slot grid, but slots are skipped whenever the
scheduled witness misses its turn, so the offset between a slot and its block
number drifts with height. The client used to read that offset once at the head,
spot-check it a thousand blocks back and trust it everywhere, which asks
TronGrid for a window minutes away from the one requested as soon as the window
is far below the head. These tests pin the mapping to the block headers.

The numbers are mainnet as measured on 2026-12-19: head block 88,999,758 with
offset 510,224,952, and block 88,719,778 with offset 510,224,864 - 88 slots, or
264 seconds, of drift. TVvKwC3N8WVenMRjg7Wnx72rVaxsAkFXCe has a confirmed 7.22
USDT transfer in that block, and the demo returned an empty trace for a window
containing it.
"""

from __future__ import annotations

from app.core.config import Settings
from app.services.tron_client import TronClient


USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
VICTIM = "TVvKwC3N8WVenMRjg7Wnx72rVaxsAkFXCe"
HOP = "TQwTswa4rQ4noJQtEdxCrZAAxKHFvBw5Bi"

SLOT_MS = 3_000
HEAD_NUMBER = 88_999_758
HEAD_OFFSET = 510_224_952
WINDOW_FROM = 88_719_770
WINDOW_TO = 88_719_790
LOCAL_OFFSET = 510_224_864
TRANSFER_BLOCK = 88_719_778


class StubResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status

    def json(self) -> dict:
        return self._payload


class DriftingTronGrid:
    """TronGrid with the real drift: the head grid is right, the old blocks are not.

    It filters transfers on the timestamps the client asks for, exactly as the
    live endpoint does, so a client that maps blocks through the head grid gets
    the same empty answer the demo got.
    """

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.queries: list[tuple[int, int]] = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):  # noqa: A002
        if url.endswith("/wallet/getnowblock"):
            return StubResponse(
                {"block_header": {"raw_data": {"number": HEAD_NUMBER, "timestamp": (HEAD_NUMBER + HEAD_OFFSET) * SLOT_MS}}}
            )
        if url.endswith("/wallet/getblockbynum"):
            number = int((json or {}).get("num", 0))
            return StubResponse(
                {"block_header": {"raw_data": {"number": number, "timestamp": self.timestamp_of(number)}}}
            )
        if "/transactions/trc20" in url:
            params = params or {}
            low = int(params.get("min_timestamp", 0))
            high = int(params.get("max_timestamp", 2**63 - 1))
            self.queries.append((low, high))
            rows = [row for row in self.rows if low <= int(row["block_timestamp"]) <= high]
            return StubResponse({"data": rows, "meta": {"page_size": len(rows)}})
        raise AssertionError(f"unexpected url {url}")

    @staticmethod
    def timestamp_of(block_number: int) -> int:
        # The grid holds near the head, which is all the old spot-check looked at.
        if block_number >= HEAD_NUMBER - 1_000:
            return (block_number + HEAD_OFFSET) * SLOT_MS
        return (block_number + LOCAL_OFFSET) * SLOT_MS


def transfer(block: int, value: int = 7_220_000, tx: str = "41" * 32) -> dict:
    return {
        "block_timestamp": (block + LOCAL_OFFSET) * SLOT_MS,
        "from": VICTIM,
        "to": HOP,
        "type": "Transfer",
        "value": str(value),
        "transaction_id": tx,
        "token_info": {"address": USDT_CONTRACT, "decimals": 6, "name": "Tether USD", "symbol": "USDT"},
    }


def build_client(rows: list[dict]) -> tuple[TronClient, DriftingTronGrid]:
    session = DriftingTronGrid(rows)
    return TronClient(Settings(), api_url="https://tron.example", session=session), session


def test_timestamp_for_block_comes_from_the_block_header() -> None:
    client, _ = build_client([])
    assert client.timestamp_for_block(WINDOW_FROM) == (WINDOW_FROM + LOCAL_OFFSET) * SLOT_MS


def test_transfer_inside_the_window_is_returned() -> None:
    client, session = build_client([transfer(TRANSFER_BLOCK)])
    logs = client.get_transfer_logs_for_participant(VICTIM, WINDOW_FROM, WINDOW_TO)
    assert session.queries, "the client never queried transfers"
    low, high = session.queries[0]
    assert low <= (TRANSFER_BLOCK + LOCAL_OFFSET) * SLOT_MS <= high, "asked TronGrid for the wrong window"
    assert len(logs) == 1, "a transfer inside the window was dropped"
    assert logs[0]["blockNumber"] == TRANSFER_BLOCK


def test_transfer_outside_the_window_is_still_dropped() -> None:
    client, _ = build_client([transfer(WINDOW_TO + 5, tx="42" * 32), transfer(WINDOW_FROM - 5, tx="43" * 32)])
    assert client.get_transfer_logs_for_participant(VICTIM, WINDOW_FROM, WINDOW_TO) == []
