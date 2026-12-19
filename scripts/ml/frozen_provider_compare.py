"""Compare two history providers on the same frozen-set wallets.

The frozen set's features came from one provider. Reading the same wallets
through another one changes the inputs the model sees, so the only question
worth asking is whether the ranking holds up on the wallets both providers can
read: precision at the top, and the ROC AUC behind it, on the same addresses.

    python scripts/ml/frozen_provider_compare.py --dry-run          # plumbing check
    python scripts/ml/frozen_provider_compare.py --provider alchemy --pages 10
    python scripts/ml/frozen_provider_compare.py --provider alchemy --pages 10 --write /tmp/compare.json

The baseline side is the frozen set's published features, scored by the shipped
artifact. The new side is a fresh fetch through the chosen provider, features
rebuilt the way the frozen set built them. Rows whose new fetch produced no
profile are left out of the same-rows comparison and counted separately, so a
provider that reads fewer wallets cannot look better by being scored on less.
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

from app.services.ml.features import build_profiles  # noqa: E402
from app.services.ml.model import RiskModel  # noqa: E402
from app.services.wallet_history import (  # noqa: E402
    HISTORY_COMPLETE,
    HistoryBudget,
    WalletHistoryCache,
    WalletHistoryProvider,
)
from scripts.ml.frozen_eval import _auc, _average_precision  # noqa: E402

DEPLOYED = ROOT / "app" / "data" / "ml" / "risk_model.json"
FROZEN = ROOT / "app" / "data" / "ml" / "frozen_set.json"


def profile_features(events, address: str) -> dict | None:
    profile = build_profiles(events).get(address.lower())
    return dict(profile.features) if profile is not None else None


def rank_report(pairs: list[tuple[float, int]]) -> dict:
    ranked = sorted(pairs, key=lambda pair: -pair[0])
    report: dict = {
        "rows": len(ranked),
        "scam": sum(1 for _score, label in ranked if label == 1),
        "roc_auc": round(_auc(pairs), 4) if pairs else None,
        "average_precision": round(_average_precision(ranked), 4) if pairs else None,
    }
    for k in (5, 10, 25, 50):
        if len(ranked) >= k:
            report[f"precision_at_{k}"] = round(sum(1 for _s, label in ranked[:k] if label == 1) / k, 3)
    return report


def verify_cached(
    cache: WalletHistoryCache, addresses: list[str], pages: int, fresh: WalletHistoryProvider
) -> dict:
    """Re-read wallets the cache already answered and compare the counts.

    A cache that returns different rows for the same wallet would make the
    comparison a measurement of the cache rather than of the provider, so the
    run refuses to finish on a disagreement. ``fresh`` is a provider over a
    throwaway cache, so its answers come from the source.
    """

    disagreements = []
    checked = 0
    for address in addresses:
        cached = cache.get(address, "ethereum", pages, "alchemy:eth")
        if cached is None:
            continue
        checked += 1
        reread = fresh.history_with_source(address)
        if len(reread.events) != len(cached[0]):
            disagreements.append(
                {"address_tail": address[-6:], "cached_rows": len(cached[0]), "fresh_rows": len(reread.events)}
            )
    return {"checked": checked, "disagreements": disagreements}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("alchemy", "blockscout"), default="alchemy")
    parser.add_argument("--pages", type=int, default=10, help="pages per direction on the new side")
    parser.add_argument("--minutes", type=float, default=20.0, help="wall-clock budget")
    parser.add_argument(
        "--limit", type=int, default=0, help="score only the first N rows, to prove the harness on a few wallets"
    )
    parser.add_argument("--cache", type=Path, default=Path("/tmp/frozen/provider_compare.sqlite3"))
    parser.add_argument("--frozen", default=str(FROZEN))
    parser.add_argument("--model", default=str(DEPLOYED))
    parser.add_argument("--write", type=Path, default=None)
    parser.add_argument(
        "--verify-cached",
        type=int,
        default=0,
        help="re-read this many already-cached wallets and stop on a row-count disagreement",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="use the frozen features on both sides; the two reports must come out identical",
    )
    args = parser.parse_args()

    rpc_url = os.getenv("ETHEREUM_RPC_URL", "")
    if not args.dry_run and args.provider == "alchemy" and "alchemy" not in rpc_url.lower():
        print(json.dumps({"error": "ETHEREUM_RPC_URL is not an Alchemy endpoint"}))
        return 2

    model = RiskModel.load(Path(args.model))
    payload = json.loads(Path(args.frozen).read_text())
    rows = payload["rows"]
    if args.limit:
        rows = rows[: args.limit]
    provider = WalletHistoryProvider(
        WalletHistoryCache(args.cache),
        budget=HistoryBudget(pages=2),
        alchemy_rpc_url=rpc_url if args.provider == "alchemy" and not args.dry_run else None,
        alchemy_pages=args.pages,
    )

    deadline = time.monotonic() + args.minutes * 60
    baseline: list[tuple[float, int]] = []
    candidate: list[tuple[float, int]] = []
    same_rows_baseline: list[tuple[float, int]] = []
    same_rows_candidate: list[tuple[float, int]] = []
    newly: list[dict] = []
    statuses: Counter = Counter()
    read = 0

    for row in rows:
        address = str(row["address"]).lower()
        label = int(row["label"])
        base_score = model.score(row["features"])[0]
        baseline.append((base_score, label))

        if args.dry_run:
            new_features, status, source = row["features"], HISTORY_COMPLETE, "frozen"
        else:
            if time.monotonic() > deadline:
                statuses["not_read"] += 1
                continue
            history = provider.history_with_source(address)
            read += 1
            status, source = history.status, history.source
            new_features = profile_features(history.events, address)
            if read % 25 == 0:
                print(f"{read} read, {len(newly)} newly readable so far", flush=True)

        statuses[status] += 1
        if new_features is None:
            continue
        new_score = model.score(new_features)[0]
        candidate.append((new_score, label))
        if row.get("censored"):
            newly.append({"label": label, "score": round(new_score, 4), "status": status, "source": source})
            continue
        same_rows_baseline.append((base_score, label))
        same_rows_candidate.append((new_score, label))

    verification = {"checked": 0, "disagreements": []}
    if args.verify_cached and not args.dry_run:
        import tempfile

        seen = [str(row["address"]).lower() for row in rows][: args.verify_cached]
        with tempfile.TemporaryDirectory() as scratch:
            fresh = WalletHistoryProvider(
                WalletHistoryCache(Path(scratch) / "fresh.sqlite3"),
                budget=HistoryBudget(pages=2),
                alchemy_rpc_url=rpc_url,
                alchemy_pages=args.pages,
            )
            verification = verify_cached(provider.cache, seen, provider.alchemy_depth(), fresh)
        if verification["disagreements"]:
            print(json.dumps({"stopped": "cached rows disagree with a fresh read", **verification}, indent=2))
            return 3

    report = {
        "provider": args.provider,
        "cache_verified": verification,
        "pages": args.pages,
        "dry_run": args.dry_run,
        "statuses": dict(sorted(statuses.items())),
        "newly_readable_censored": len(newly),
        "newly_readable_scam": sum(1 for item in newly if item["label"] == 1),
        "all_rows": {"baseline": rank_report(baseline), "candidate": rank_report(candidate)},
        "same_rows": {
            "rows": len(same_rows_baseline),
            "baseline": rank_report(same_rows_baseline),
            "candidate": rank_report(same_rows_candidate),
        },
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    print(json.dumps(report, indent=2))
    if args.write:
        args.write.parent.mkdir(parents=True, exist_ok=True)
        args.write.write_text(json.dumps({"report": report, "newly_readable": newly}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
