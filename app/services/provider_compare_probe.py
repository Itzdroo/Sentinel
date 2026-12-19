"""Run the frozen-set provider comparison inside the app's environment.

The comparison needs the history provider's key, and that key lives in this
service's environment, so the script has to run here. This starts it as a
subprocess from the app, repeats it until no wallet is left unread, and logs
only what the script printed: counts, precision and AUC. No address, no
endpoint, no key.

Off by default. PROVIDER_COMPARE_RUN turns it on for one boot; the flags are
the ones the script documents, so the guardrails stay in the script rather
than being re-implemented here.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

FLAG = "PROVIDER_COMPARE_RUN"
APP_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = APP_ROOT / "scripts" / "ml" / "frozen_provider_compare.py"
MAX_PASSES = 5
TOTAL_MINUTES = 110.0
UNREAD = re.compile(r"unread[^0-9]{0,12}(\d+)")


def _log_tail(stdout: str, exit_code: int, pass_number: int) -> None:
    """Log the script's own summary lines, without addresses."""

    lines = [line for line in stdout.splitlines() if line.strip()]
    keep = [line for line in lines if not line.startswith(" ") and len(line) < 400]
    for line in keep[-12:]:
        logger.info("provider_compare pass=%s exit=%s %s", pass_number, exit_code, line)


def run_compare() -> None:
    deadline = time.monotonic() + TOTAL_MINUTES * 60
    for pass_number in range(1, MAX_PASSES + 1):
        if time.monotonic() > deadline:
            logger.info("provider_compare stopped=deadline pass=%s", pass_number)
            return
        command = [
            sys.executable,
            str(SCRIPT),
            "--provider",
            "alchemy",
            "--pages",
            os.getenv("PROVIDER_COMPARE_PAGES", "2"),
            "--minutes",
            os.getenv("PROVIDER_COMPARE_MINUTES", "25"),
            "--verify-cached",
            "3",
            "--write",
            "/tmp/compare.json",
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=TOTAL_MINUTES * 60)
        except Exception as exc:  # a diagnostic must never break boot
            logger.info("provider_compare ok=false reason=%s", type(exc).__name__)
            return
        _log_tail(result.stdout or "", result.returncode, pass_number)
        if result.returncode == 3:
            logger.info("provider_compare stopped=cache_disagreement pass=%s", pass_number)
            return
        if result.returncode != 0:
            logger.info("provider_compare stopped=exit_%s pass=%s", result.returncode, pass_number)
            return
        match = UNREAD.search(result.stdout or "")
        unread = int(match.group(1)) if match else 0
        if unread == 0:
            logger.info("provider_compare finished pass=%s", pass_number)
            return
    logger.info("provider_compare stopped=pass_limit")


def start_compare() -> None:
    if os.getenv(FLAG, "false").lower() not in {"1", "true", "yes", "on"}:
        return
    threading.Thread(target=run_compare, daemon=True).start()
