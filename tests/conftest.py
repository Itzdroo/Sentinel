from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.schemas import (  # noqa: E402
    AnalysisMetadata,
    DecodedTransferEvent,
    SankeyPayload,
    UseCaseReport,
)

ADDR = "0x" + "ab" * 20
CONTRACT = "0x" + "cd" * 20


def address(label: str) -> str:
    """Deterministic 20-byte hex address from a short label."""
    return "0x" + label.encode().hex().ljust(40, "0")[:40]


def tx(label: str) -> str:
    return "0x" + label.encode().hex().ljust(64, "0")[:64]


def make_event(
    *,
    frm: str,
    to: str,
    amount: float,
    block: int,
    log_index: int = 0,
    token: str = "TKN",
    tx_label: str | None = None,
) -> DecodedTransferEvent:
    return DecodedTransferEvent(
        contract_address=CONTRACT,
        event_type="erc20_transfer",
        asset_standard="ERC20",
        from_address=frm,
        to_address=to,
        value_raw=int(amount * 10**18),
        amount=amount,
        token_symbol=token,
        decimals=18,
        block_number=block,
        block_timestamp=1_700_000_000 + block * 12,
        tx_hash=tx(tx_label or f"{frm[:6]}-{to[:6]}-{block}-{log_index}"),
        log_index=log_index,
    )


@pytest.fixture()
def event_factory():
    return make_event


@pytest.fixture()
def empty_payload() -> SankeyPayload:
    report = UseCaseReport(profile="incident_response", title="Test", summary="Test summary")
    metadata = AnalysisMetadata(
        target=ADDR,
        target_type="address",
        analysis_profile="incident_response",
        from_block=0,
        to_block=10,
        max_depth=1,
        raw_log_count=0,
        decoded_event_count=0,
        graph_node_count=0,
        graph_link_count=0,
    )
    return SankeyPayload(nodes=[], links=[], anomalies=[], report=report, metadata=metadata)
