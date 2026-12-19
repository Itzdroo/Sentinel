from __future__ import annotations

import pytest

from app.services.plain_text import amount, at_block, block, count, plural, when


def test_counts_pluralise_and_separate_thousands() -> None:
    assert count(0, "transfer") == "0 transfers"
    assert count(1, "transfer") == "1 transfer"
    assert count(2, "wallet") == "2 wallets"
    assert count(1231, "transfer") == "1,231 transfers"
    assert count(1, "exchange or custodian compliance team", plural="exchange and custodian compliance teams") == (
        "1 exchange or custodian compliance team"
    )


def test_plural_returns_only_the_noun() -> None:
    assert plural(1, "finding") == "finding"
    assert plural(3, "finding") == "findings"


def test_amounts_carry_separators_and_no_false_precision() -> None:
    assert amount(4_300_000) == "4,300,000"
    assert amount(12_500) == "12,500"
    assert amount(12.5) == "12.50"
    assert amount(0.5) == "0.5"


def test_blocks_carry_separators() -> None:
    assert block(26_641_042) == "26,641,042"


def test_a_block_with_a_timestamp_leads_with_the_date() -> None:
    assert when(1_766_000_100) == "17 Dec 2025 at 19:35 UTC"
    assert at_block(26_641_042, 1_766_000_100) == "on 17 Dec 2025 at 19:35 UTC (block 26,641,042)"
    assert at_block(26_641_042) == "at block 26,641,042"


def test_no_generated_string_says_wallet_s() -> None:
    """The sweep that this module exists for."""

    from pathlib import Path

    app = Path(__file__).resolve().parents[1] / "app"
    offenders = []
    for path in app.rglob("*.py"):
        if path.name == "plain_text.py":
            continue
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            if "(s)" in line and "f\"" in line:
                offenders.append(f"{path.relative_to(app)}:{number}")
    assert offenders == []
