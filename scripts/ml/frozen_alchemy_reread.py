"""Re-read the frozen set's censored wallets through Alchemy.

The frozen set marks a wallet censored when Blockscout cut its history at the
page cap, and a cut history understates how busy a wallet is, so those rows are
left out of the precision number by default. Alchemy pages 1,000 transfers at a
time against Blockscout's 50, so the same wallets may be readable whole.

This reads every censored wallet through the history provider - Alchemy first,
Blockscout as the fallback, each row marked with the provider that answered -
and prints how many became readable. Run it where the app's environment is,
because that is where the RPC URL lives:

    python scripts/ml/frozen_alchemy_reread.py --minutes 5
    python scripts/ml/frozen_alchemy_reread.py --minutes 5 --write /tmp/reread.json

It prints counts, never an address and never the URL.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.services.wallet_history import (  # noqa: E402
    ALCHEMY_SOURCE,
    HISTORY_COMPLETE,
    HISTORY_PAGE_CAP,
    HistoryBudget,
    WalletHistoryCache,
    WalletHistoryProvider,
)

FROZEN = ROOT / "app" / "data" / "ml" / "frozen_set.json"
PAGES = 2


def censored_addresses(path: Path = FROZEN) -> list[dict]:
    frozen = json.loads(path.read_text())
    return [row for row in frozen["rows"] if row.get("censored")]


def summarise(results: list[dict]) -> dict:
    """The counts the question is asking for."""

    by_status = Counter(result["status"] for result in results)
    readable = [
        result
        for result in results
        if result["status"] in (HISTORY_COMPLETE, HISTORY_PAGE_CAP) and result["events"] >= 2
    ]
    whole = [result for result in readable if result["status"] == HISTORY_COMPLETE]
    return {
        "censored_rows": len(results),
        "readable": len(readable),
        "readable_whole": len(whole),
        "by_status": dict(sorted(by_status.items())),
        "by_source": dict(sorted(Counter(result["source"] for result in results).items())),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=float, default=5.0, help="wall-clock budget")
    parser.add_argument("--pages", type=int, default=PAGES, help="pages per direction")
    parser.add_argument("--cache", type=Path, default=Path("/tmp/frozen/alchemy_reread.sqlite3"))
    parser.add_argument("--write", type=Path, default=None, help="also write the per-wallet results here")
    parser.add_argument("--limit", type=int, default=0, help="stop after this many wallets")
    args = parser.parse_args()

    rpc_url = os.getenv("ETHEREUM_RPC_URL", "")
    if "alchemy" not in rpc_url.lower():
        print(json.dumps({"error": "ETHEREUM_RPC_URL is not an Alchemy endpoint, so there is nothing to re-read"}))
        return 2

    provider = WalletHistoryProvider(
        WalletHistoryCache(args.cache),
        budget=HistoryBudget(pages=max(1, min(args.pages, 10))),
        alchemy_rpc_url=rpc_url,
    )
    pending = censored_addresses()
    if args.limit:
        pending = pending[: args.limit]
    deadline = time.monotonic() + args.minutes * 60
    results: list[dict] = []
    for row in pending:
        if time.monotonic() > deadline:
            print(f"stopped at the time budget with {len(pending) - len(results)} unread", flush=True)
            break
        address = str(row["address"]).lower()
        history = provider.history_with_source(address)
        results.append(
            {
                "address": address,
                "label": row["label"],
                "status": history.status,
                "source": history.source,
                "events": len(history.events),
            }
        )
        print(
            f"{len(results)}/{len(pending)} {history.source} {history.status} events={len(history.events)}",
            flush=True,
        )

    summary = summarise(results)
    summary["alchemy_answered"] = sum(1 for result in results if result["source"] == ALCHEMY_SOURCE)
    summary["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(json.dumps(summary, indent=2))
    if args.write:
        args.write.parent.mkdir(parents=True, exist_ok=True)
        args.write.write_text(json.dumps({"summary": summary, "results": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
