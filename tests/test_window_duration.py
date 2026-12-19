"""The structural window is a duration, and Ethereum is unchanged by construction.

The rules ask "did this happen quickly", and a block count answers that
differently on every chain: two blocks is 24s on Ethereum and 6s on TRON. These
tests pin the conversion, including the Ethereum case that must not move, so a
later change cannot quietly turn the window back into a block count.
"""

from __future__ import annotations

import pytest

from app.core.chains import MAX_WINDOW_BLOCKS, blocks_for_window, window_blocks_for
from app.models.schemas import AnalyzeRequest

DEFAULT_WINDOW_SECONDS = 24.0


def test_the_default_window_is_two_ethereum_blocks() -> None:
    # The detectors ran with two blocks before this change; that must not move.
    assert blocks_for_window("ethereum", DEFAULT_WINDOW_SECONDS) == 2


def test_the_same_duration_is_more_blocks_on_a_faster_chain() -> None:
    assert blocks_for_window("tron", DEFAULT_WINDOW_SECONDS) == 8  # 3s blocks
    assert blocks_for_window("bsc", DEFAULT_WINDOW_SECONDS) == 8  # 3s blocks
    assert blocks_for_window("polygon", DEFAULT_WINDOW_SECONDS) == 12  # 2s blocks
    assert blocks_for_window("base", DEFAULT_WINDOW_SECONDS) == 12


def test_a_very_fast_chain_is_capped_and_says_so() -> None:
    blocks, capped = window_blocks_for("arbitrum", DEFAULT_WINDOW_SECONDS)
    assert blocks == MAX_WINDOW_BLOCKS
    assert capped is True
    assert window_blocks_for("ethereum", DEFAULT_WINDOW_SECONDS) == (2, False)


def test_zero_seconds_is_zero_blocks() -> None:
    assert blocks_for_window("ethereum", 0) == 0
    assert window_blocks_for("tron", 0) == (0, False)


def test_the_request_carries_a_duration_not_a_block_count() -> None:
    request = AnalyzeRequest(target="0x" + "1" * 40, from_block=1)
    assert request.narrow_window_seconds == DEFAULT_WINDOW_SECONDS
    assert not hasattr(request, "narrow_block_window")


def test_the_pipeline_converts_once_for_the_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    """An analysis on TRON must reach the detectors with the TRON window."""

    from pathlib import Path

    from app.core.config import Settings
    from app.models.schemas import TokenMetadata
    from app.services.ingestion import IngestionResult
    from app.services.pipeline import FlowAnalyzer
    from app.services.web3_client import TRANSFER_TOPIC

    root = "TVvKwC3N8WVenMRjg7Wnx72rVaxsAkFXCe"
    hop = "TQwTswa4rQ4noJQtEdxCrZAAxKHFvBw5Bi"
    token = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
    raw = {
        "blockNumber": "100",
        "blockHash": "0x" + "b" * 64,
        "address": token,
        "topics": [TRANSFER_TOPIC, "0x" + "0" * 24 + "1" * 40, "0x" + "0" * 24 + "2" * 40],
        "data": hex(1_000_000),
        "transactionHash": "0x" + "c" * 64,
        "transactionIndex": "0x0",
        "logIndex": "0",
        "removed": False,
    }

    class Client:
        address_codec = __import__("app.core.addressing", fromlist=["TRON_CODEC"]).TRON_CODEC

        def ensure_connected(self) -> None:
            return None

        def normalize_address(self, address: str) -> str:
            return address

        def get_block_timestamp(self, block_number: int) -> int:
            return 1_700_000_000 + int(block_number)

        def get_token_metadata(self, address: str) -> TokenMetadata:
            return TokenMetadata(contract_address=token, symbol="USDT", decimals=6)

    settings = Settings(cache_enabled=False, persistence_path=Path("/tmp/x.sqlite3"), analytics_db_path=Path("/tmp/a.sqlite3"), ml_history_pages=0)
    analyzer = FlowAnalyzer(settings)
    analyzer._clients["tron"] = Client()
    analyzer._provider_fingerprints["tron"] = "test"
    monkeypatch.setattr(analyzer, "etherscan_for", lambda chain: (_ for _ in ()).throw(RuntimeError("no abi")))
    monkeypatch.setattr(analyzer.ingestion, "fetch", lambda request, client: IngestionResult(raw_logs=[raw], warnings=[]))

    seen: dict[str, int] = {}
    original = analyzer.feature_store.analyze

    def spy(graph, events, **kwargs):
        seen["window"] = kwargs.get("narrow_block_window")
        return original(graph, events, **kwargs)

    monkeypatch.setattr(analyzer.feature_store, "analyze", spy)
    analyzer.analyze(
        AnalyzeRequest(target=root, from_block=100, to_block=100, chain="tron", narrow_window_seconds=24.0)
    )
    assert seen["window"] == 8, "24s on TRON is eight 3-second blocks, not two"


def test_every_chain_default_is_the_same_duration() -> None:
    """One duration, different block counts: the whole point of the change."""

    from app.core.chains import CHAIN_REGISTRY, blocks_for_window, describe_chains

    described = {row["key"]: row for row in describe_chains()}
    for key, config in CHAIN_REGISTRY.items():
        assert described[key]["default_window_seconds"] == config.default_window_seconds
        assert config.default_window_seconds == 24.0, key
        assert config.default_block_window == blocks_for_window(key, config.default_window_seconds), key

    assert blocks_for_window("ethereum", 24.0) == 2
    assert blocks_for_window("tron", 24.0) == 8


def test_the_chain_list_tells_the_page_where_the_cap_is() -> None:
    """The form has to say when it cannot cover the window that was asked for."""

    from app.core.chains import MAX_WINDOW_BLOCKS, blocks_for_window, describe_chains

    rows = {row["key"]: row for row in describe_chains()}
    assert all(row["max_window_blocks"] == MAX_WINDOW_BLOCKS for row in rows.values())

    # The one chain whose default already binds the cap: the page has to be able
    # to say "24s is 96 slots, the search stops at 60" instead of quietly
    # searching 15s.
    assert blocks_for_window("arbitrum", 24.0) == MAX_WINDOW_BLOCKS
    assert 24.0 / rows["arbitrum"]["block_seconds"] > rows["arbitrum"]["max_window_blocks"]
    assert 24.0 / rows["ethereum"]["block_seconds"] <= rows["ethereum"]["max_window_blocks"]
