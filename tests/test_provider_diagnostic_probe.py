from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.models.schemas import DecodedTransferEvent
from app.services import provider_diagnostic_probe as probe
from app.services.wallet_history import HISTORY_COMPLETE, HISTORY_PAGE_CAP


def event(*, token="USDC", decimals=6, value=10, timestamp=1_700_000_000, counterparty="0xabc"):
    return DecodedTransferEvent(
        contract_address="0xtoken",
        event_type="erc20_transfer",
        asset_standard="ERC20",
        from_address=counterparty,
        to_address="0xfeed",
        value_raw=value,
        amount=float(value),
        token_symbol=token,
        decimals=decimals,
        block_number=1,
        block_timestamp=timestamp,
        tx_hash="0xhash",
        log_index=0,
    )


def history(events, source="alchemy:eth", status=HISTORY_COMPLETE):
    return SimpleNamespace(events=events, source=source, status=status)


class FakeProvider:
    def __init__(self, rows_by_address, status=HISTORY_COMPLETE):
        self.rows_by_address = rows_by_address
        self.status = status

    def history_with_source(self, address, chain="ethereum"):
        return history(self.rows_by_address(address), status=self.status)


def test_summarise_counts_shape_not_rows():
    summary = probe.summarise(
        [
            event(token="USDC", value=0),
            event(token="USDT", decimals=6),
            event(token="USDT", decimals=6, timestamp=0),
            event(token="DAI", decimals=18, counterparty="0xdef"),
        ]
    )

    assert summary["rows"] == 4
    assert summary["tokens"] == {"USDT": 2, "USDC": 1, "DAI": 1}
    assert summary["decimals"] == {"USDC": 6, "USDT": 6, "DAI": 18}
    assert summary["zero_value"] == 1
    assert summary["no_timestamp"] == 1
    assert summary["counterparties"] == 3


def test_addresses_come_from_the_environment_and_keep_order(monkeypatch):
    monkeypatch.setenv(probe.ADDRESSES_ENV, "0xAAA,0xBBB\n0xaaa")
    monkeypatch.delenv(probe.ADDRESSES_FILE_ENV, raising=False)

    assert probe._addresses() == ["0xAAA", "0xBBB"]


def test_addresses_can_come_from_a_file(monkeypatch, tmp_path):
    path = tmp_path / "wallets.txt"
    path.write_text("0xAAA\n0xBBB\n")
    monkeypatch.delenv(probe.ADDRESSES_ENV, raising=False)
    monkeypatch.setenv(probe.ADDRESSES_FILE_ENV, str(path))

    assert probe._addresses() == ["0xAAA", "0xBBB"]


def test_a_run_logs_one_line_per_wallet_per_provider_and_a_diff(monkeypatch, caplog):
    monkeypatch.setenv(probe.ADDRESSES_ENV, "0x1111111111aa,0x2222222222bb")
    monkeypatch.setenv(probe.PROVIDERS_ENV, "alchemy,blockscout")
    monkeypatch.setattr(
        probe,
        "_provider",
        lambda name, pages: FakeProvider(
            lambda address: [event(token="USDC"), event(token="USDC")]
            if name == "alchemy"
            else [event(token="USDC")]
        ),
    )

    with caplog.at_level(logging.INFO, logger=probe.__name__):
        probe.run_diagnostic()

    lines = [record.getMessage() for record in caplog.records if not record.getMessage().startswith("provider_diagnostic script_present")]
    assert lines[0].startswith("provider_diagnostic started wallets=2 providers=alchemy,blockscout")
    assert sum(1 for line in lines if "provider=alchemy" in line) == 2
    assert sum(1 for line in lines if "provider=blockscout" in line) == 2
    assert sum(1 for line in lines if "provider_diagnostic diff" in line) == 2
    assert lines[-1].startswith("provider_diagnostic finished wallets=2")
    assert "source=builtin" in lines[-1]
    assert len(lines) <= probe.MAX_LINES + 3


def test_no_full_address_is_logged(monkeypatch, caplog):
    address = "0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
    monkeypatch.setenv(probe.ADDRESSES_ENV, address)
    monkeypatch.setenv(probe.PROVIDERS_ENV, "alchemy")
    monkeypatch.setattr(probe, "_provider", lambda name, pages: FakeProvider(lambda addr: [event()]))

    with caplog.at_level(logging.INFO, logger=probe.__name__):
        probe.run_diagnostic()

    assert "adbeef" in caplog.text
    assert address not in caplog.text


def test_a_page_capped_fetch_says_so(monkeypatch, caplog):
    monkeypatch.setenv(probe.ADDRESSES_ENV, "0x1111111111aa")
    monkeypatch.setenv(probe.PROVIDERS_ENV, "alchemy")
    monkeypatch.setattr(
        probe,
        "_provider",
        lambda name, pages: FakeProvider(lambda address: [event()], status=HISTORY_PAGE_CAP),
    )

    with caplog.at_level(logging.INFO, logger=probe.__name__):
        probe.run_diagnostic()

    assert "status=page_cap" in caplog.text


def test_a_failing_provider_is_named_not_raised(monkeypatch, caplog):
    monkeypatch.setenv(probe.ADDRESSES_ENV, "0x1111111111aa")
    monkeypatch.setenv(probe.PROVIDERS_ENV, "alchemy")

    class Broken:
        def history_with_source(self, address, chain="ethereum"):
            raise RuntimeError("rpc said no")

    monkeypatch.setattr(probe, "_provider", lambda name, pages: Broken())

    with caplog.at_level(logging.INFO, logger=probe.__name__):
        probe.run_diagnostic()

    assert "error=RuntimeError" in caplog.text
    assert "provider_diagnostic finished" in caplog.text


def test_the_flag_off_starts_nothing(monkeypatch):
    monkeypatch.delenv(probe.FLAG, raising=False)
    started: list[object] = []
    monkeypatch.setattr(probe.threading, "Thread", lambda **kwargs: started.append(kwargs))

    probe.start_diagnostic()

    assert started == []


def test_no_addresses_is_a_skip_not_a_crash(monkeypatch, caplog):
    monkeypatch.delenv(probe.ADDRESSES_ENV, raising=False)
    monkeypatch.delenv(probe.ADDRESSES_FILE_ENV, raising=False)

    with caplog.at_level(logging.INFO, logger=probe.__name__):
        probe.run_diagnostic()

    assert "skipped=no_addresses" in caplog.text


def test_the_line_cap_holds(monkeypatch, caplog):
    addresses = ",".join(f"0x{i:040x}" for i in range(40))
    monkeypatch.setenv(probe.ADDRESSES_ENV, addresses)
    monkeypatch.setenv(probe.PROVIDERS_ENV, "alchemy,blockscout")
    monkeypatch.setattr(probe, "_provider", lambda name, pages: FakeProvider(lambda address: [event()]))

    with caplog.at_level(logging.INFO, logger=probe.__name__):
        probe.run_diagnostic()

    wallet_lines = [record for record in caplog.records if "wallet=" in record.getMessage()]
    assert len(wallet_lines) <= probe.MAX_LINES + 1


def test_the_boot_line_says_whether_the_script_is_in_the_image(monkeypatch, caplog):
    monkeypatch.setenv(probe.ADDRESSES_ENV, "0x1111111111aa")
    monkeypatch.setenv(probe.PROVIDERS_ENV, "alchemy")
    monkeypatch.setattr(probe, "SCRIPT", Path("/nonexistent/provider_row_diff_probe.py"))
    monkeypatch.setattr(probe, "_provider", lambda name, pages: FakeProvider(lambda address: [event()]))

    with caplog.at_level(logging.INFO, logger=probe.__name__):
        probe.run_diagnostic()

    assert "provider_diagnostic script_present=False" in caplog.text
    assert "source=builtin" in caplog.text


def test_a_present_script_is_run_and_its_lines_logged(monkeypatch, tmp_path, caplog):
    script = tmp_path / "provider_row_diff_probe.py"
    script.write_text("print('wallet=aa11 rows=12 vs 9 verdict=row count')\n")
    monkeypatch.setattr(probe, "SCRIPT", script)
    monkeypatch.setenv(probe.ADDRESSES_ENV, "0x1111111111aa")

    with caplog.at_level(logging.INFO, logger=probe.__name__):
        probe.run_diagnostic()

    assert "provider_diagnostic script_present=True" in caplog.text
    assert "verdict=row count" in caplog.text
    assert "source=script" in caplog.text
