"""What the shipped artifact scores, at the view it is actually served on.

Production traces a few blocks, so the features the risk engine computes come
from a short slice of each wallet's history, while the artifact was fitted on a
wallet's own fetched history. This script measures that gap on one named sample
instead of arguing about it: every wallet's transfer history is fetched once,
the same features are rebuilt at several slice widths, and the shipped artifact
scores each view.

Usage:

    python scripts/ml/sources.py
    python scripts/ml/serving_view.py --per-class 50

It prints a table of ROC AUC, PR AUC and the share of each class that lands in
the model's high band, and writes ``serving_view.json`` next to the artifact
with the sample it used, so the number can be re-derived or challenged.

The widths mirror the deployed cap (``MAX_BLOCK_RANGE``, 5 blocks) and wider
windows a paid RPC plan would allow, plus the widened view the serving change
actually uses: the wallet's whole fetched history.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from app.services.ml.features import build_profiles  # noqa: E402
from app.services.ml.model import RiskModel  # noqa: E402
from scripts.ml import metrics as M  # noqa: E402
from scripts.ml.blockscout import BlockscoutClient, BlockscoutError  # noqa: E402
from scripts.ml.dataset import (  # noqa: E402
    BUILD_DIR,
    CACHE_DIR,
    HOLDER_TOKENS,
    MAX_PAGES,
    SEED,
    all_known_addresses,
    load_labels,
    sample,
    to_event,
)

WIDTHS: tuple[tuple[str, int | None], ...] = (
    ("5 blocks (deployed cap)", 5),
    ("20 blocks", 20),
    ("100 blocks", 100),
    ("30,000 blocks", 30_000),
    ("widened history", None),
)


def _slice(events, width: int | None):
    """The busiest contiguous slice of a wallet's own history at this width."""

    if width is None:
        return events
    blocks = sorted({event.block_number for event in events})
    if not blocks:
        return []
    best_block, best_count = blocks[0], -1
    for block in blocks:
        count = sum(1 for other in blocks if 0 <= other - block <= width)
        if count > best_count:
            best_block, best_count = block, count
    return [event for event in events if 0 <= event.block_number - best_block <= width]


def _features(events) -> dict[str, float] | None:
    if len(events) < 2:
        return None
    profiles = build_profiles(events)
    if not profiles:
        return None
    # build_profiles keys by wallet; the row we want is the busiest one.
    busiest = max(profiles.values(), key=lambda profile: profile.event_count)
    return busiest.features


def ordinary_holders(client: BlockscoutClient, wanted: int) -> list[str]:
    excluded = all_known_addresses()
    picked: list[str] = []
    for token, _symbol in HOLDER_TOKENS:
        if len(picked) >= wanted:
            break
        try:
            holders = client.token_holders(token, pages=3, start_page=3)
        except BlockscoutError as exc:
            print(f"holders: {exc}")
            continue
        for item in holders:
            party = item.get("address") or {}
            address = str(party.get("hash") or "").lower()
            if len(address) != 42 or address in excluded or address in picked:
                continue
            if party.get("is_contract"):
                continue
            if party.get("name") or (party.get("metadata") or {}).get("tags") or party.get("public_tags"):
                continue
            picked.append(address)
            if len(picked) >= wanted:
                break
    return picked


def fetch(client: BlockscoutClient, addresses: list[str], *, workers: int = 4) -> dict[str, list]:
    """Fetch several wallets at once; the public API tolerates a few readers."""

    from concurrent.futures import ThreadPoolExecutor

    def one(address: str):
        try:
            transfers, _capped = client.token_transfers_capped(address, max_pages=MAX_PAGES)
        except BlockscoutError as exc:
            print(f"fetch {address}: {exc}")
            return address, None
        events = [event for event in (to_event(row) for row in transfers) if event is not None]
        return address, events if len(events) >= 2 else None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return {address: events for address, events in pool.map(one, addresses) if events}




def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--per-class", type=int, default=50)
    parser.add_argument("--seed", type=int, default=SEED + 3)
    parser.add_argument("--artifact", default=str(ROOT / "app" / "data" / "ml" / "risk_model.json"))
    parser.add_argument("--out", default=str(ROOT / "app" / "data" / "ml" / "serving_view.json"))
    args = parser.parse_args()

    model = RiskModel.load(Path(args.artifact))
    client = BlockscoutClient(CACHE_DIR / "blockscout", pause=0.2)

    scam = sample(load_labels("scamsniffer")["addresses"], args.per_class, args.seed)
    print(f"scam candidates: {len(scam)}")
    scam_events = fetch(client, scam)
    print(f"scam with history: {len(scam_events)}")

    holders = ordinary_holders(client, args.per_class)
    print(f"ordinary candidates: {len(holders)}")
    ordinary_events = fetch(client, holders)
    print(f"ordinary with history: {len(ordinary_events)}")

    rows = [(address, 1) for address in scam_events] + [(address, 0) for address in ordinary_events]
    table = []
    for label, width in WIDTHS:
        y, scores = [], []
        for address, target in rows:
            features = _features(_slice(scam_events.get(address) or ordinary_events.get(address) or [], width))
            if features is None:
                continue
            score, _drivers = model.score(features)
            y.append(target)
            scores.append(score)
        if len(set(y)) < 2:
            table.append({"view": label, "n": len(y)})
            continue
        y_array, score_array = np.array(y), np.array(scores)
        summary = M.summarise(y_array, score_array, k=25)
        high = float(np.mean(score_array[y_array == 1] >= model.high_band))
        high_neg = float(np.mean(score_array[y_array == 0] >= model.high_band))
        table.append(
            {
                "view": label,
                "n": int(len(y)),
                "roc_auc": round(float(summary["roc_auc"]), 4),
                "pr_auc": round(float(summary["pr_auc"]), 4),
                "scam_in_high_band": round(high, 3),
                "ordinary_in_high_band": round(high_neg, 3),
            }
        )
        print(f"{label:26s} n={len(y):4d} roc={summary['roc_auc']:.4f} pr={summary['pr_auc']:.4f} "
              f"scam-high={high:.1%} ordinary-high={high_neg:.1%}")

    payload = {
        "artifact": Path(args.artifact).name,
        "artifact_version": model.version,
        "measured_at": date.today().isoformat(),
        "seed": args.seed,
        "per_class": args.per_class,
        "scam_addresses": sorted(scam_events),
        "ordinary_addresses": sorted(ordinary_events),
        "source": "ScamSniffer blacklist positives, Blockscout token holders as ordinary wallets",
        "table": table,
    }
    Path(args.out).write_text(json.dumps(payload, indent=2) + "\n")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
