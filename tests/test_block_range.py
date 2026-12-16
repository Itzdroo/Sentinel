from __future__ import annotations

import pytest

from app.core.config import Settings
from app.core.exceptions import RpcQueryError
from app.models.schemas import AnalyzeRequest
from app.services.ingestion import IngestionEngine, IngestionResult
from app.services.web3_client import EthereumClient

ADDR = "0x" + "ab" * 20


def make_request(**overrides) -> AnalyzeRequest:
    base = {"target": ADDR, "from_block": 100}
    base.update(overrides)
    return AnalyzeRequest(**base)


def test_empty_to_block_defaults_to_latest():
    assert make_request(to_block="").to_block == "latest"
    assert make_request(to_block="   ").to_block == "latest"
    assert make_request(to_block="latest").to_block == "latest"
    assert make_request(to_block="250").to_block == 250


def test_block_range_capped_with_warning():
    settings = Settings(max_block_range=5)

    class FakeClient:
        def __init__(self):
            self.settings = settings
            self.max_block_range = settings.max_block_range
            self.max_block_range = settings.max_block_range
            self.seen = None

        def resolve_block_range(self, from_block, to_block):
            return from_block, 200

    client = FakeClient()
    engine = IngestionEngine()

    captured = {}

    def fake_trace(**kwargs):
        captured.update(kwargs)
        return IngestionResult(raw_logs=[])

    engine._trace_address = fake_trace
    result = engine.fetch(make_request(to_block=200), client)
    assert captured["to_block"] == 104  # 100 + 5 - 1
    assert any("capped to 5 blocks" in warning for warning in result.warnings)


def test_block_range_within_cap_not_clamped():
    settings = Settings(max_block_range=10)

    class FakeClient:
        def __init__(self):
            self.settings = settings
            self.max_block_range = settings.max_block_range

        def resolve_block_range(self, from_block, to_block):
            return from_block, 104

    engine = IngestionEngine()
    captured = {}
    engine._trace_address = lambda **kwargs: (captured.update(kwargs) or IngestionResult(raw_logs=[]))
    result = engine.fetch(make_request(to_block=104), FakeClient())
    assert captured["to_block"] == 104
    assert not any("capped" in warning for warning in result.warnings)


def test_log_fetch_error_message_guides_user(monkeypatch):
    settings = Settings()
    client = EthereumClient(settings, rpc_url="http://localhost:8545")

    def fail(operation, action):
        raise RpcQueryError("RPC failed while attempting to fetch transfer logs", details={"error": "boom"})

    monkeypatch.setattr(client, "_rpc_call", fail)
    with pytest.raises(RpcQueryError) as excinfo:
        client._get_logs_in_range(start_block=100, end_block=100, topics=[], filter_address=None)
    assert "narrower From/To block window" in excinfo.value.message
