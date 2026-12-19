"""Re-read the frozen set's censored wallets once, and log only the counts.

The frozen set marks a wallet censored when Blockscout cut its history at the
page cap. This reads each of those wallets through the history provider -
Alchemy first, Blockscout as the fallback - and reports how many came back
whole, how many still hit a cap, how many were rate-limited, and how much each
provider produced.

It is a boot-time diagnostic behind ALCHEMY_REREAD_PROBE, off by default. The
line it logs carries counts only: no address, no endpoint, no key.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import Counter
from pathlib import Path

from app.core.config import APP_DIR
from app.services.wallet_history import (
    ALCHEMY_SOURCE,
    BLOCKSCOUT_SOURCE,
    HISTORY_COMPLETE,
    HISTORY_DISABLED,
    HISTORY_PAGE_CAP,
    HISTORY_RATE_LIMITED,
    HISTORY_READ_ERROR,
    HistoryBudget,
    WalletHistoryCache,
    WalletHistoryProvider,
)

logger = logging.getLogger(__name__)

FROZEN = APP_DIR / "data" / "ml" / "frozen_set.json"
PROBE_FLAG = "ALCHEMY_REREAD_PROBE"
DEFAULT_MINUTES = 10.0


def censored_rows(path: Path = FROZEN) -> list[dict]:
    frozen = json.loads(path.read_text())
    return [row for row in frozen["rows"] if row.get("censored")]


def reread_counts(provider: WalletHistoryProvider, rows: list[dict], deadline: float) -> dict:
    by_status: Counter[str] = Counter()
    by_source: Counter[str] = Counter()
    events_by_source: Counter[str] = Counter()
    readable_whole = 0
    readable = 0
    unread = 0
    for row in rows:
        if time.monotonic() > deadline:
            unread = len(rows) - sum(by_status.values())
            break
        history = provider.history_with_source(str(row["address"]).lower())
        by_status[history.status] += 1
        by_source[history.source] += 1
        events_by_source[history.source] += len(history.events)
        if history.status in (HISTORY_COMPLETE, HISTORY_PAGE_CAP) and len(history.events) >= 2:
            readable += 1
            if history.status == HISTORY_COMPLETE:
                readable_whole += 1
    return {
        "censored": len(rows),
        "readable": readable,
        "readable_whole": readable_whole,
        "unread": unread,
        "complete": by_status.get(HISTORY_COMPLETE, 0),
        "page_cap": by_status.get(HISTORY_PAGE_CAP, 0),
        "rate_limited": by_status.get(HISTORY_RATE_LIMITED, 0),
        "read_error": by_status.get(HISTORY_READ_ERROR, 0),
        "disabled": by_status.get(HISTORY_DISABLED, 0),
        "alchemy_wallets": by_source.get(ALCHEMY_SOURCE, 0),
        "blockscout_wallets": by_source.get(BLOCKSCOUT_SOURCE, 0),
        "alchemy_rows": events_by_source.get(ALCHEMY_SOURCE, 0),
        "blockscout_rows": events_by_source.get(BLOCKSCOUT_SOURCE, 0),
    }


def run_reread_probe(rpc_url: str, minutes: float = DEFAULT_MINUTES) -> None:
    """Run the re-read once and log one line of counts."""

    try:
        if "alchemy" not in (rpc_url or "").lower():
            logger.info("alchemy_reread_probe skipped=not_alchemy")
            return
        rows = censored_rows()
        provider = WalletHistoryProvider(
            WalletHistoryCache(Path("/tmp/frozen/alchemy_reread.sqlite3")),
            budget=HistoryBudget(pages=2),
            alchemy_rpc_url=rpc_url,
        )
        counts = reread_counts(provider, rows, time.monotonic() + minutes * 60)
    except Exception as exc:  # a diagnostic must never break boot
        logger.info("alchemy_reread_probe ok=false reason=%s", type(exc).__name__)
        return
    logger.info(
        "alchemy_reread_probe "
        + " ".join(f"{key}={value}" for key, value in counts.items())
    )


def start_reread_probe(rpc_url: str) -> None:
    """Start the re-read off the boot path when the flag asks for it."""

    if os.getenv(PROBE_FLAG, "false").lower() not in {"1", "true", "yes", "on"}:
        return
    minutes = float(os.getenv("ALCHEMY_REREAD_PROBE_MINUTES", str(DEFAULT_MINUTES)) or DEFAULT_MINUTES)
    thread = threading.Thread(target=run_reread_probe, args=(rpc_url, minutes), daemon=True)
    thread.start()
