from __future__ import annotations

import pytest

from app.core.config import Settings
from app.models.schemas import AnalyzeRequest, DecodedTransferEvent
from app.services.coverage import build_coverage
from app.services.ingestion import IngestionEngine, IngestionResult

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ROOT = "0x" + "aa" * 20
A = "0x" + "bb" * 20
B = "0x" + "cc" * 20
C = "0x" + "dd" * 20


def topic(address: str) -> str:
    return "0x" + address.lower().removeprefix("0x").rjust(64, "0")


def log(sender: str, recipient: str, value: int, block: int, index: int = 0) -> dict:
    return {
        "address": "0x" + "ee" * 20,
        "topics": [TRANSFER_TOPIC, topic(sender), topic(recipient)],
        "data": "0x" + format(value, "064x"),
        "transactionHash": "0x" + f"{block:04x}".rjust(64, "0"),
        "blockNumber": block,
        "logIndex": index,
    }


class FakeClient:
    """A chain client whose transfers are a fixed adjacency map."""

    def __init__(self, edges: dict[str, list[dict]], *, budget: int = 50) -> None:
        self.edges = {key.lower(): value for key, value in edges.items()}
        self.settings = Settings()
        self.max_trace_addresses = budget
        self.max_block_range = 100_000
        self.queried: list[str] = []

    def normalize_address(self, address: str) -> str:
        return address

    def resolve_block_range(self, from_block, to_block):
        return from_block, to_block if isinstance(to_block, int) else 100

    @staticmethod
    def log_tx_hash(log_entry: dict) -> str:
        return log_entry["transactionHash"]

    def get_transfer_logs_for_contract(self, contract_address, from_block, to_block):
        return []

    def get_transfer_logs_for_participant(self, address, from_block, to_block):
        self.queried.append(address.lower())
        return list(self.edges.get(address.lower(), []))


def request(**overrides) -> AnalyzeRequest:
    base = {"target": ROOT, "from_block": 0, "to_block": 100}
    base.update(overrides)
    return AnalyzeRequest(**base)


def test_depth_two_fetches_the_wallets_one_hop_further_out() -> None:
    edges = {
        ROOT: [log(ROOT, A, 1_000, 1)],
        A: [log(A, B, 900, 2)],
        B: [log(B, C, 800, 3)],
    }
    shallow = FakeClient(edges)
    IngestionEngine().fetch(request(max_depth=1), shallow)
    assert B.lower() not in shallow.queried, "depth one never asks about the second hop"

    deep = FakeClient(edges)
    result = IngestionEngine().fetch(request(max_depth=2), deep)
    assert B.lower() in deep.queried
    assert result.depth_reached == 2
    assert result.requested_depth == 2


def test_the_default_request_depth_is_two() -> None:
    assert request().max_depth == 2


def test_the_address_budget_keeps_the_wallets_carrying_the_most_value() -> None:
    """Budget pressure must drop the smallest branch, not the last one queued."""

    edges = {
        ROOT: [
            log(ROOT, A, 1, 1, index=0),
            log(ROOT, B, 1_000_000, 1, index=1),
            log(ROOT, C, 500_000, 1, index=2),
        ],
    }
    client = FakeClient(edges, budget=2)  # the root plus one counterparty
    result = IngestionEngine().fetch(request(max_depth=1), client)

    assert B.lower() in client.queried, "the branch with the most value is the one kept"
    assert A.lower() not in client.queried
    assert any("highest-value" in warning for warning in result.warnings)


def test_coverage_names_the_inflow_it_cannot_prove() -> None:
    result = IngestionResult(
        raw_logs=[],
        queried_addresses={ROOT.lower(), A.lower()},
        discovered_addresses={ROOT.lower(), A.lower(), B.lower()},
        requested_depth=2,
        depth_reached=1,
    )
    events = [
        event(B, ROOT, 60.0),
        event(A, ROOT, 40.0),
    ]
    coverage = build_coverage(result, events, root=ROOT)

    assert coverage.wallets_queried == 2
    assert coverage.wallets_discovered == 3
    assert coverage.wallets_not_queried == 1
    assert coverage.inflow_from_unqueried_wallets == pytest.approx(60.0)
    assert coverage.inflow_from_unqueried_share == pytest.approx(0.6)


def test_coverage_carries_every_truncation_forward() -> None:
    class Record:
        address = "TDii6"
        reason = "value_cap"
        total_rows = 1_204
        kept_rows = 1_000
        dropped_rows = 204
        dropped_value = 191_509.0
        largest_dropped_value = 191_509.0
        token_symbol = "USDT"

    result = IngestionResult(raw_logs=[], queried_addresses={ROOT.lower()}, truncations=[Record()])
    coverage = build_coverage(result, [], root=ROOT)
    assert len(coverage.truncated) == 1
    assert coverage.truncated[0].dropped_rows == 204
    assert coverage.truncated[0].largest_dropped_value == pytest.approx(191_509.0)


def event(frm: str, to: str, amount: float) -> DecodedTransferEvent:
    return DecodedTransferEvent(
        contract_address="0x" + "ee" * 20,
        event_type="erc20_transfer",
        asset_standard="ERC20",
        from_address=frm,
        to_address=to,
        value_raw=int(amount * 10**18),
        amount=amount,
        token_symbol="USDT",
        decimals=18,
        block_number=1,
        block_timestamp=1_796_000_000,
        tx_hash="0x" + "11" * 32,
        log_index=0,
    )
