from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

from app.services import provider_compare_probe as probe


def test_flags_omit_limit_unless_asked(monkeypatch):
    monkeypatch.delenv("PROVIDER_COMPARE_LIMIT", raising=False)
    assert "--limit" not in probe._flags()

    monkeypatch.setenv("PROVIDER_COMPARE_LIMIT", "20")
    flags = probe._flags()
    assert flags[flags.index("--limit") + 1] == "20"


def test_flags_carry_the_documented_guardrails(monkeypatch):
    monkeypatch.setenv("PROVIDER_COMPARE_MINUTES", "5")
    monkeypatch.setenv("PROVIDER_COMPARE_PAGES", "2")
    monkeypatch.setenv("PROVIDER_COMPARE_VERIFY_CACHED", "3")
    flags = probe._flags()
    assert flags[flags.index("--provider") + 1] == "alchemy"
    assert flags[flags.index("--minutes") + 1] == "5"
    assert flags[flags.index("--pages") + 1] == "2"
    assert flags[flags.index("--verify-cached") + 1] == "3"


def test_start_compare_does_nothing_when_the_flag_is_off(monkeypatch):
    monkeypatch.delenv(probe.FLAG, raising=False)
    started: list[object] = []
    monkeypatch.setattr(probe.threading, "Thread", lambda **kwargs: started.append(kwargs))

    probe.start_compare()

    assert started == []


def test_a_pass_is_visible_from_start_to_finish(monkeypatch, tmp_path: Path, caplog):
    script = tmp_path / "fake_compare.py"
    script.write_text("print('wallets=58 unread=0 complete=58')\n")
    monkeypatch.setattr(probe, "SCRIPT", script)
    monkeypatch.delenv("PROVIDER_COMPARE_LIMIT", raising=False)
    monkeypatch.setattr(probe, "HEARTBEAT_SECONDS", 0.05)

    with caplog.at_level(logging.INFO, logger=probe.__name__):
        probe.run_compare()

    text = caplog.text
    assert "provider_compare started" in text
    assert "pass=1 begin" in text
    assert "pass=1 end exit=0" in text
    assert "duration_s=" in text
    assert "provider_compare finished pass=1" in text


def test_a_slow_pass_announces_it_is_still_alive(monkeypatch, tmp_path: Path, caplog):
    script = tmp_path / "slow_compare.py"
    script.write_text("import time\ntime.sleep(0.4)\nprint('unread 0')\n")
    monkeypatch.setattr(probe, "SCRIPT", script)
    monkeypatch.delenv("PROVIDER_COMPARE_LIMIT", raising=False)
    monkeypatch.setattr(probe, "HEARTBEAT_SECONDS", 0.05)

    with caplog.at_level(logging.INFO, logger=probe.__name__):
        probe.run_compare()

    assert "alive elapsed_s=" in caplog.text
    assert "provider_compare finished pass=1" in caplog.text


def test_a_failing_pass_reports_the_exit_code_and_stops(monkeypatch, tmp_path: Path, caplog):
    script = tmp_path / "broken_compare.py"
    script.write_text("import sys\nsys.stderr.write('boom https://rpc.example/key123\\n')\nsys.exit(4)\n")
    monkeypatch.setattr(probe, "SCRIPT", script)
    monkeypatch.delenv("PROVIDER_COMPARE_LIMIT", raising=False)

    with caplog.at_level(logging.INFO, logger=probe.__name__):
        probe.run_compare()

    text = caplog.text
    assert "pass=1 end exit=4" in text
    assert "stopped=exit_4" in text
    assert "key123" not in text
    assert "<url>" in text

def test_indented_report_lines_survive(monkeypatch, tmp_path: Path, caplog):
    script = tmp_path / "reporting_compare.py"
    script.write_text(
        "import json\n"
        "print(json.dumps({'wallets': 58, 'precision_at_25': {'alchemy': 0.88}}, indent=2))\n"
    )
    monkeypatch.setattr(probe, "SCRIPT", script)
    monkeypatch.delenv("PROVIDER_COMPARE_LIMIT", raising=False)

    with caplog.at_level(logging.INFO, logger=probe.__name__):
        probe.run_compare()

    text = caplog.text
    assert '"wallets": 58' in text
    assert '"precision_at_25"' in text
