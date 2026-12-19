"""An analysis has to get all the way to a payload, not just to its parts.

The scoring-view branch shipped a call that put two risk-engine arguments into
the AnalysisMetadata constructor. Every request would have raised TypeError
while building the metadata, and the suite was green because nothing ran
FlowAnalyzer.analyze end to end. These tests drive the real pipeline over a
stubbed client so that a request path which cannot produce a payload fails here
first.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.config import Settings
from app.core.exceptions import AnalyzerError
from app.models.schemas import AnalyzeRequest, TokenMetadata
from app.services.ingestion import IngestionEngine, IngestionResult
from app.services.pipeline import FlowAnalyzer
from app.services.web3_client import TRANSFER_TOPIC

VICTIM = "0x" + "1" * 40
HOP = "0x" + "2" * 40
LEAF = "0x" + "3" * 40
TOKEN = "0x" + "d" * 40


def _transfer_log(sender: str, recipient: str, amount: int, block: int, index: int) -> dict:
    return {
        "blockNumber": str(block),
        "blockHash": "0x" + "b" * 64,
        "address": TOKEN,
        "topics": [
            TRANSFER_TOPIC,
            "0x" + "0" * 24 + sender[2:],
            "0x" + "0" * 24 + recipient[2:],
        ],
        "data": hex(amount),
        "transactionHash": "0x" + f"{block:064x}",
        "transactionIndex": "0x0",
        "logIndex": str(index),
        "removed": False,
    }


class StubClient:
    """Only what analyze() asks the RPC client for once ingestion is stubbed."""

    from app.core.addressing import EVM_CODEC as address_codec  # noqa: F401

    def ensure_connected(self) -> None:
        return None

    def normalize_address(self, address: str) -> str:
        return address.lower()

    def get_block_timestamp(self, block_number: int) -> int:
        return 1_700_000_000 + int(block_number)

    def get_token_metadata(self, address: str) -> TokenMetadata:
        return TokenMetadata(contract_address=TOKEN, symbol="USDT", decimals=6)


class StubEtherscan:
    def get_contract_abi(self, address: str):
        raise AnalyzerError("no ABI in tests")


@pytest.fixture()
def analyzer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FlowAnalyzer:
    settings = Settings(
        cache_enabled=False,
        ml_history_pages=0,  # no explorer calls from a unit test
        persistence_path=tmp_path / "cache.sqlite3",
        analytics_db_path=tmp_path / "analytics.sqlite3",
    )
    flow = FlowAnalyzer(settings)
    flow._clients["ethereum"] = StubClient()
    flow._provider_fingerprints["ethereum"] = "test-provider"
    monkeypatch.setattr(flow, "etherscan_for", lambda chain: StubEtherscan())
    monkeypatch.setattr(
        flow.ingestion,
        "fetch",
        lambda request, client: IngestionResult(
            raw_logs=[
                _transfer_log(VICTIM, HOP, 100_000_000, 100, 0),
                _transfer_log(HOP, LEAF, 95_000_000, 101, 1),
            ],
            warnings=[],
        ),
    )
    return flow


def _request(**overrides) -> AnalyzeRequest:
    base = {"target": VICTIM, "from_block": 100, "to_block": 101, "use_cache": False}
    base.update(overrides)
    return AnalyzeRequest(**base)


def test_an_analysis_reaches_a_serialised_payload(analyzer: FlowAnalyzer) -> None:
    payload = analyzer.analyze(_request())

    assert payload.metadata.raw_log_count == 2
    assert payload.metadata.decoded_event_count == 2
    assert payload.metadata.chain == "ethereum"
    assert payload.metadata.target == VICTIM
    assert payload.report is not None
    assert payload.nodes and payload.links


def test_the_risk_assessment_is_attached_to_the_payload(analyzer: FlowAnalyzer) -> None:
    payload = analyzer.analyze(_request())

    assert payload.ml_risk is not None
    assert payload.ml_risk.model_version
    assert payload.ml_risk.exit_hop is not None
    # The note is the string the UI and the API print next to the ranking, so it
    # has to survive the pipeline rather than only the engine's own tests.
    assert payload.ml_risk.note


def test_the_metadata_rejects_arguments_it_does_not_declare(analyzer: FlowAnalyzer) -> None:
    """Guards the exact failure the branch shipped: stray engine arguments.

    AnalysisMetadata forbids extra fields, so passing the risk engine's wiring
    into it raises instead of being silently ignored. This test states that
    contract, so a future edit that moves those arguments back fails loudly.
    """

    from app.models.schemas import AnalysisMetadata

    payload = analyzer.analyze(_request())
    metadata = payload.metadata
    for name in ("history_provider", "widen_limit"):
        assert name not in metadata.model_dump()
        with pytest.raises(Exception):
            AnalysisMetadata(**{**metadata.model_dump(), name: object()})
