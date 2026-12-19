"""Summarise what two history providers return for the same wallets.

The comparison run showed that Alchemy's rows score differently on the same
wallets, and the reason is in the rows themselves: how many there are, which
tokens they name, how many counterparties they touch, how many carry no value
or no timestamp, and what decimals each token reports. Printing the rows
answers that question and floods a log window that keeps about fifty lines, so
this prints the shape of the answer instead: one line per wallet per provider,
plus a diff line when both providers were asked.

Off by default. PROVIDER_DIAGNOSTIC_RUN turns it on for one boot, with the
wallets named in PROVIDER_DIAGNOSTIC_ADDRESSES (comma separated) or in the file
PROVIDER_DIAGNOSTIC_ADDRESSES_FILE. Only address tails are logged, never a
whole address, and the total number of lines is capped.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path

from app.models.schemas import DecodedTransferEvent
from app.services.wallet_history import (
    HistoryBudget,
    WalletHistoryCache,
    WalletHistoryProvider,
)

logger = logging.getLogger(__name__)

FLAG = "PROVIDER_DIAGNOSTIC_RUN"
PROVIDERS_ENV = "PROVIDER_DIAGNOSTIC_PROVIDERS"
ADDRESSES_ENV = "PROVIDER_DIAGNOSTIC_ADDRESSES"
ADDRESSES_FILE_ENV = "PROVIDER_DIAGNOSTIC_ADDRESSES_FILE"
PAGES_ENV = "PROVIDER_DIAGNOSTIC_PAGES"
DEFAULT_PROVIDERS = "alchemy"
DEFAULT_PAGES = 2
MAX_LINES = 45
MAX_TOKENS = 5
CACHE_DIR = Path("/tmp/diagnostic")
APP_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = APP_ROOT / "scripts" / "ml" / "provider_row_diff_probe.py"
MAX_SCRIPT_LINES = 45


def _truthy(value: str | None) -> bool:
    return (value or "false").strip().lower() in {"1", "true", "yes", "on"}


def _addresses() -> list[str]:
    """The wallets to ask about, from the environment, in the order given."""

    raw = os.getenv(ADDRESSES_ENV, "").strip()
    if not raw:
        path = os.getenv(ADDRESSES_FILE_ENV, "").strip()
        if path:
            try:
                raw = Path(path).read_text()
            except OSError:
                logger.info("provider_diagnostic skipped=addresses_unreadable")
                return []
    seen: list[str] = []
    for part in raw.replace("\n", ",").split(","):
        address = part.strip()
        if address and address.lower() not in {s.lower() for s in seen}:
            seen.append(address)
    return seen


def _providers() -> list[str]:
    raw = os.getenv(PROVIDERS_ENV, DEFAULT_PROVIDERS)
    wanted = [part.strip().lower() for part in raw.split(",") if part.strip()]
    return [name for name in ("alchemy", "blockscout") if name in wanted]


def _tail(address: str) -> str:
    return address[-6:].lower()


def summarise(events: list[DecodedTransferEvent]) -> dict:
    """The shape of a fetch, as counts rather than rows."""

    tokens = Counter()
    decimals: dict[str, int] = {}
    counterparties: set[str] = set()
    zero_value = 0
    no_timestamp = 0
    for event in events:
        tokens[event.token_symbol or "?"] += 1
        decimals.setdefault(event.token_symbol or "?", event.decimals)
        if event.from_address:
            counterparties.add(event.from_address.lower())
        if event.to_address:
            counterparties.add(event.to_address.lower())
        if event.value_raw == 0:
            zero_value += 1
        if not event.block_timestamp:
            no_timestamp += 1
    return {
        "rows": len(events),
        "tokens": dict(sorted(tokens.items(), key=lambda item: (-item[1], item[0]))),
        "decimals": decimals,
        "counterparties": len(counterparties),
        "zero_value": zero_value,
        "no_timestamp": no_timestamp,
    }


def _decimals_text(decimals: dict[str, int]) -> str:
    if not decimals:
        return "-"
    items = sorted(decimals.items())[:MAX_TOKENS]
    return ",".join(f"{symbol}:{places}" for symbol, places in items)


def _line(wallet_tail: str, provider: str, summary: dict, status: str, source: str) -> str:
    tokens = ",".join(f"{symbol}:{count}" for symbol, count in list(summary["tokens"].items())[:MAX_TOKENS]) or "-"
    return (
        f"provider_diagnostic wallet={wallet_tail} provider={provider} source={source or '-'} "
        f"rows={summary['rows']} tokens={tokens} counterparties={summary['counterparties']} "
        f"zero_value={summary['zero_value']} no_timestamp={summary['no_timestamp']} "
        f"decimals={_decimals_text(summary['decimals'])} status={status}"
    )


def _diff_line(wallet_tail: str, first: dict, second: dict, names: tuple[str, str]) -> str:
    left, right = names
    left_tokens = set(first["tokens"])
    right_tokens = set(second["tokens"])
    return (
        f"provider_diagnostic diff wallet={wallet_tail} "
        f"{left}_rows={first['rows']} {right}_rows={second['rows']} "
        f"same_tokens={len(left_tokens & right_tokens)} "
        f"only_{left}={','.join(sorted(left_tokens - right_tokens)) or '-'} "
        f"only_{right}={','.join(sorted(right_tokens - left_tokens)) or '-'} "
        f"same_counterparties={first['counterparties'] == second['counterparties']} "
        f"same_decimals={first['decimals'] == second['decimals']}"
    )


def _provider(name: str, pages: int) -> WalletHistoryProvider:
    """One provider per name, each with its own cache so neither feeds the other."""

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache = WalletHistoryCache(CACHE_DIR / f"{name}.sqlite3")
    if name == "alchemy":
        return WalletHistoryProvider(
            cache,
            budget=HistoryBudget(pages=pages),
            alchemy_rpc_url=os.getenv("ETHEREUM_RPC_URL", ""),
            alchemy_pages=pages,
        )
    return WalletHistoryProvider(cache, budget=HistoryBudget(pages=pages), alchemy_rpc_url=None)


def script_flags() -> list[str]:
    """What the probe script is told, from the environment, in one place."""

    flags: list[str] = []
    pages = os.getenv(PAGES_ENV, "").strip()
    if pages:
        flags += ["--pages", pages]
    addresses = _addresses()
    if addresses:
        flags += ["--addresses", ",".join(addresses)]
    return flags


def run_script() -> bool:
    """Run the probe script if it is in the image, logging what it printed.

    The script is the ML agent's, and it prints its own short diff. The cap
    here is the log window, not the script: a probe that prints more than the
    window holds has produced an answer nobody can read.
    """

    present = SCRIPT.is_file()
    try:
        shown = str(SCRIPT.relative_to(APP_ROOT))
    except ValueError:
        shown = SCRIPT.name
    logger.info("provider_diagnostic script_present=%s path=%s", present, shown)
    if not present:
        return False
    command = [sys.executable, str(SCRIPT), *script_flags()]
    started = time.monotonic()
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=900)
    except Exception as exc:  # a diagnostic must never break boot
        logger.info("provider_diagnostic script=error reason=%s", type(exc).__name__)
        return True
    lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    for line in lines[:MAX_SCRIPT_LINES]:
        logger.info("provider_diagnostic %s", line[:300])
    if len(lines) > MAX_SCRIPT_LINES:
        logger.info("provider_diagnostic script_lines_capped=%s", len(lines) - MAX_SCRIPT_LINES)
    if result.returncode != 0:
        tail = [line.strip()[:300] for line in (result.stderr or "").splitlines() if line.strip()][-3:]
        for line in tail:
            logger.info("provider_diagnostic script_stderr %s", line)
    logger.info(
        "provider_diagnostic script=done exit=%s lines=%s duration_s=%.1f",
        result.returncode,
        len(lines),
        time.monotonic() - started,
    )
    return True

def run_diagnostic(provider_factory=None) -> None:
    factory = provider_factory or _provider
    addresses = _addresses()
    providers = _providers()
    try:
        pages = int(os.getenv(PAGES_ENV, str(DEFAULT_PAGES)))
    except ValueError:
        pages = DEFAULT_PAGES
    if not addresses or not providers:
        logger.info(
            "provider_diagnostic skipped=%s",
            "no_addresses" if not addresses else "no_providers",
        )
        return
    started = time.monotonic()
    if run_script():
        logger.info(
            "provider_diagnostic finished wallets=%s duration_s=%.1f source=script",
            len(addresses),
            time.monotonic() - started,
        )
        return
    logger.info(
        "provider_diagnostic started wallets=%s providers=%s pages=%s at=%s",
        len(addresses),
        ",".join(providers),
        pages,
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )
    emitted = 0
    built = {name: factory(name, pages) for name in providers}
    for address in addresses:
        summaries: dict[str, dict] = {}
        for name in providers:
            if emitted >= MAX_LINES:
                logger.info("provider_diagnostic capped=%s", MAX_LINES)
                return
            try:
                history = built[name].history_with_source(address, "ethereum")
            except Exception as exc:  # a diagnostic must never break boot
                logger.info(
                    "provider_diagnostic wallet=%s provider=%s error=%s",
                    _tail(address),
                    name,
                    type(exc).__name__,
                )
                emitted += 1
                continue
            summary = summarise(history.events)
            summaries[name] = summary
            logger.info(_line(_tail(address), name, summary, history.status, history.source))
            emitted += 1
        if len(summaries) == 2:
            logger.info(_diff_line(_tail(address), summaries["alchemy"], summaries["blockscout"], ("alchemy", "blockscout")))
            emitted += 1
    logger.info(
        "provider_diagnostic finished wallets=%s lines=%s duration_s=%.1f source=builtin",
        len(addresses),
        emitted,
        time.monotonic() - started,
    )


def start_diagnostic() -> None:
    if not _truthy(os.getenv(FLAG)):
        return
    logger.info("provider_diagnostic boot flag=%s", FLAG)
    threading.Thread(target=run_diagnostic, daemon=True).start()
