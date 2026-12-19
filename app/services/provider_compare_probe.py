"""Run the frozen-set provider comparison inside the app's environment.

The comparison needs the history provider's key, and that key lives in this
service's environment, so the script has to run here. This starts it as a
subprocess from the app, repeats it until no wallet is left unread, and logs
only what the script printed: counts, precision and AUC. No address, no
endpoint, no key.

Every step is logged with a timestamp: the run starting and with which flags,
each pass beginning, a heartbeat while a pass is in flight, and each pass
ending with its exit code and duration. A run that dies leaves a last line
behind, so silence in the log means a slow pass rather than a dead one.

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
HEARTBEAT_SECONDS = 30.0
UNREAD = re.compile(r"unread[^0-9]{0,12}(\d+)")
URL = re.compile(r"https?://\S+")


def _truthy(value: str | None) -> bool:
    return (value or "false").strip().lower() in {"1", "true", "yes", "on"}


def _flags() -> list[str]:
    """The script's flags, from the environment, in one place."""

    flags = [
        "--provider",
        "alchemy",
        "--pages",
        os.getenv("PROVIDER_COMPARE_PAGES", "2"),
        "--minutes",
        os.getenv("PROVIDER_COMPARE_MINUTES", "25"),
        "--verify-cached",
        os.getenv("PROVIDER_COMPARE_VERIFY_CACHED", "3"),
        "--write",
        "/tmp/compare.json",
    ]
    limit = os.getenv("PROVIDER_COMPARE_LIMIT", "").strip()
    if limit and limit != "0":
        flags += ["--limit", limit]
    return flags


def _scrub(line: str) -> str:
    """Drop anything that looks like an endpoint, in case a traceback holds one."""

    return URL.sub("<url>", line).strip()


def _log_tail(stdout: str, exit_code: int, pass_number: int) -> None:
    """Log what the script printed, without addresses.

    The script prints its report as indented JSON, so indentation cannot be a
    filter: stripping it is what keeps the numbers, and the length cap is what
    keeps a stray payload out of the log.
    """

    lines = [_scrub(line.strip()) for line in stdout.splitlines() if line.strip()]
    for line in lines[-120:]:
        logger.info("provider_compare pass=%s exit=%s %s", pass_number, exit_code, line[:400])


def _log_stderr(stderr: str, pass_number: int) -> None:
    lines = [_scrub(line) for line in stderr.splitlines() if line.strip()]
    for line in lines[-5:]:
        logger.info("provider_compare pass=%s stderr %s", pass_number, line[:400])


def _heartbeat(stop: threading.Event, pass_number: int, started: float) -> None:
    while not stop.wait(HEARTBEAT_SECONDS):
        logger.info(
            "provider_compare pass=%s alive elapsed_s=%.0f",
            pass_number,
            time.monotonic() - started,
        )


def run_compare() -> None:
    flags = _flags()
    started_run = time.monotonic()
    deadline = started_run + TOTAL_MINUTES * 60
    logger.info(
        "provider_compare started at=%s passes=%s flags=%s",
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        MAX_PASSES,
        " ".join(flags),
    )
    for pass_number in range(1, MAX_PASSES + 1):
        if time.monotonic() > deadline:
            logger.info("provider_compare stopped=deadline pass=%s", pass_number)
            return
        command = [sys.executable, str(SCRIPT), *flags]
        logger.info("provider_compare pass=%s begin at=%s", pass_number, time.strftime("%H:%M:%SZ", time.gmtime()))
        started = time.monotonic()
        stop = threading.Event()
        beat = threading.Thread(target=_heartbeat, args=(stop, pass_number, started), daemon=True)
        beat.start()
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=TOTAL_MINUTES * 60)
        except Exception as exc:  # a diagnostic must never break boot
            logger.info("provider_compare ok=false reason=%s pass=%s", type(exc).__name__, pass_number)
            return
        finally:
            stop.set()
        elapsed = time.monotonic() - started
        logger.info(
            "provider_compare pass=%s end exit=%s duration_s=%.0f",
            pass_number,
            result.returncode,
            elapsed,
        )
        _log_tail(result.stdout or "", result.returncode, pass_number)
        if result.returncode != 0:
            _log_stderr(result.stderr or "", pass_number)
        if result.returncode == 3:
            logger.info("provider_compare stopped=cache_disagreement pass=%s", pass_number)
            return
        if result.returncode != 0:
            logger.info("provider_compare stopped=exit_%s pass=%s", result.returncode, pass_number)
            return
        match = UNREAD.search(result.stdout or "")
        unread = int(match.group(1)) if match else 0
        if unread == 0:
            logger.info(
                "provider_compare finished pass=%s total_s=%.0f",
                pass_number,
                time.monotonic() - started_run,
            )
            return
        logger.info("provider_compare pass=%s unread=%s", pass_number, unread)
    logger.info("provider_compare stopped=pass_limit")


def start_compare() -> None:
    if not _truthy(os.getenv(FLAG)):
        return
    logger.info("provider_compare boot flag=%s", FLAG)
    threading.Thread(target=run_compare, daemon=True).start()
