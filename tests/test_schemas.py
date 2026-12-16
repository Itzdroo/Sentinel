from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.models.schemas import AnalyzeRequest, HeuristicThresholds

from conftest import ADDR, tx


def test_valid_address_target():
    request = AnalyzeRequest(target=ADDR, from_block=0)
    assert request.target_type == "address"
    assert request.chain == "ethereum"


def test_valid_transaction_target():
    request = AnalyzeRequest(target=tx("deadbeef"), from_block=0)
    assert request.target_type == "transaction"


def test_invalid_target_rejected():
    with pytest.raises(ValidationError):
        AnalyzeRequest(target="not-an-address", from_block=0)


def test_to_block_accepts_latest_and_numeric_string():
    assert AnalyzeRequest(target=ADDR, from_block=0, to_block="latest").to_block == "latest"
    assert AnalyzeRequest(target=ADDR, from_block=0, to_block="19000100").to_block == 19000100


def test_chain_normalization_and_validation():
    assert AnalyzeRequest(target=ADDR, from_block=0, chain="POLYGON").chain == "polygon"
    with pytest.raises(ValidationError):
        AnalyzeRequest(target=ADDR, from_block=0, chain="solana")


def test_max_total_logs_bounds():
    assert AnalyzeRequest(target=ADDR, from_block=0, max_total_logs=500).max_total_logs == 500
    with pytest.raises(ValidationError):
        AnalyzeRequest(target=ADDR, from_block=0, max_total_logs=0)


def test_thresholds_defaults_and_extra_forbidden():
    thresholds = HeuristicThresholds()
    assert thresholds.peel_ratio == 0.9
    assert thresholds.splitter_min_recipients == 6
    with pytest.raises(ValidationError):
        HeuristicThresholds(unknown_field=1)
