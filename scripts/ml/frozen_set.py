"""Build the frozen evaluation set, in stages, and record the dropout.

The holdout inside the training pipeline moves whenever the sample is rebuilt, so
a number quoted from it is a number about one sample. This builds a separate set
once: a fixed list of labelled wallets with their features, committed to the
repository, that every later change is measured against.

It is staged on purpose. Fetching a wallet's history is one Blockscout call, the
public API fails on a large share of addresses, and a single run cannot fetch
several hundred. Each invocation works for a time budget, records what it tried
and what came back, and exits; the state file is the progress.

    python scripts/ml/frozen_set.py --minutes 2
    python scripts/ml/frozen_set.py --minutes 2 --write

Attempted versus usable is recorded per class, because the dropout is part of
what the set is: a set that only reports the wallets that answered is a set that
hides how hard it was to build.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.ml.blockscout import BlockscoutClient, BlockscoutError  # noqa: E402
from scripts.ml.dataset import (  # noqa: E402
    CACHE_DIR,
    HOLDER_TOKENS,
    MAX_PAGES,
    SEED,
    all_known_addresses,
    load_labels,
    to_event,
)
from app.services.ml.features import build_profiles  # noqa: E402

STATE = Path("/tmp/frozen/state.json")
OUT = ROOT / "app" / "data" / "ml" / "frozen_set.json"
PUBLISHED = ROOT / "app" / "data" / "ml" / "build"
TARGET_PER_CLASS = 150


def _known_from_published() -> set[str]:
    """Addresses the published build already used, so the frozen set cannot overlap it."""

    known: set[str] = set()
    if not PUBLISHED.exists():
        return known
    for path in PUBLISHED.glob("*.jsonl"):
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            address = json.loads(line).get("address")
            if address:
                known.add(str(address).lower())
    return known


def _candidates(limit: int = 3000) -> dict[str, list[str]]:
    """Scam side from the blacklist, ordinary side from token holders.

    Only the published build's own addresses are excluded, not every address the
    pipeline knows about: the blacklist is the scam pool, so excluding all known
    addresses would empty it.
    """

    published = _known_from_published()
    scam = [a.lower() for a in load_labels("scamsniffer")["addresses"] if a.lower() not in published]
    random.Random(SEED + 11).shuffle(scam)
    return {"scam": scam[:limit], "ordinary": []}


def _load_state() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text())
    STATE.parent.mkdir(parents=True, exist_ok=True)
    return {"results": {}, "candidates": _candidates(), "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def _features_for(client: BlockscoutClient, address: str) -> tuple[str, dict | None, bool]:
    """Status, features and whether the history was cut at the page cap.

    The cut matters: a wallet truncated at the cap looks less busy than it is,
    and the training build excludes those rows for that reason. Recording it
    lets the frozen set be scored the same way rather than quietly including
    wallets whose activity was undercounted.
    """

    try:
        transfers, capped = client.token_transfers_capped(address, max_pages=MAX_PAGES)
    except BlockscoutError:
        return "error", None, False
    events = [event for event in (to_event(row) for row in transfers) if event is not None]
    if len(events) < 2:
        return "empty", None, capped
    profiles = build_profiles(events)
    profile = profiles.get(address)
    if profile is None:
        return "empty", None, capped
    return "usable", profile.features, capped


def _holder_pool(client: BlockscoutClient, wanted: int) -> list[str]:
    excluded = all_known_addresses() | _known_from_published()
    picked: list[str] = []
    for token, _symbol in HOLDER_TOKENS:
        if len(picked) >= wanted:
            break
        try:
            holders = client.token_holders(token, pages=3, start_page=3)
        except BlockscoutError:
            continue
        for item in holders:
            party = item.get("address") or {}
            address = str(party.get("hash") or "").lower()
            if len(address) != 42 or address in excluded or address in picked:
                continue
            if party.get("is_contract") or party.get("name") or party.get("public_tags"):
                continue
            picked.append(address)
            if len(picked) >= wanted:
                break
    return picked


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--minutes", type=float, default=2.0)
    parser.add_argument("--write", action="store_true", help="write the frozen set file from what has been fetched")
    parser.add_argument("--retries", type=int, default=3, help="fetch attempts per address before it is recorded as an error")
    parser.add_argument("--pause", type=float, default=0.25, help="minimum gap between requests, seconds")
    parser.add_argument("--workers", type=int, default=3, help="addresses fetched at once")
    parser.add_argument(
        "--retry-errors",
        action="store_true",
        help="put addresses whose fetch failed back into the queue; the public explorer fails in bursts, "
        "so a refused fetch is often a later success and would otherwise be lost from the set",
    )
    args = parser.parse_args()

    state = _load_state()
    ledger_path = STATE.parent / "retries.json"
    ledger = json.loads(ledger_path.read_text()) if ledger_path.exists() else {}
    if args.retry_errors:
        retried = {a: r for a, r in state["results"].items() if r["status"] == "error" and ledger.get(a, 0) < 2}
        for address in retried:
            del state["results"][address]
            ledger[address] = ledger.get(address, 0) + 1
        ledger_path.write_text(json.dumps(ledger))
        # Front of the queue: a refused fetch is usually a later success, and the
        # queue is walked in candidate order, so leaving them in place means a
        # second pass over them only after every fresh candidate has been tried.
        state["retry_first"] = sorted(retried) + [a for a in state.get("retry_first") or [] if a in retried]
        STATE.write_text(json.dumps(state))
        print(f"requeued {len(retried)} failed fetches, front of queue", flush=True)
    client = BlockscoutClient(CACHE_DIR / "blockscout", pause=args.pause, retries=args.retries, timeout=10.0)
    if len(state["candidates"].get("scam") or []) < 3000:
        state["candidates"]["scam"] = _candidates()["scam"]
    if not state["candidates"].get("ordinary"):
        state["candidates"]["ordinary"] = _holder_pool(client, TARGET_PER_CLASS + 200)

    deadline = time.monotonic() + args.minutes * 60
    scam_pending = [a for a in state["candidates"]["scam"] if a not in state["results"]]
    ordinary_pending = [a for a in state["candidates"]["ordinary"] if a not in state["results"]]
    # Once a class has enough usable rows, stop spending requests on it: the
    # explorer's rate is shared, so every ordinary fetch is a scam fetch not made.
    usable_now = {"scam": 0, "ordinary": 0}
    for row in state["results"].values():
        if row["status"] == "usable":
            usable_now["scam" if row["label"] == 1 else "ordinary"] += 1
    if usable_now["ordinary"] >= TARGET_PER_CLASS:
        ordinary_pending = []
    # Interleave: draining the scam pool first would leave the ordinary side at a
    # dozen rows and make the set lopsided for hours.
    pending = [address for pair in zip(scam_pending, ordinary_pending) for address in pair]
    pending += scam_pending[len(ordinary_pending):] + ordinary_pending[len(scam_pending):]
    retry_first = [a for a in state.get("retry_first") or [] if a not in state["results"]]
    if usable_now["ordinary"] >= TARGET_PER_CLASS:
        scam_set = set(state["candidates"]["scam"])
        retry_first = [a for a in retry_first if a in scam_set]
    if retry_first:
        ahead = set(retry_first)
        pending = retry_first + [a for a in pending if a not in ahead]
        print(f"{len(retry_first)} requeued fetches first", flush=True)
    labels = {a: 1 for a in state["candidates"]["scam"]}
    labels.update({a: 0 for a in state["candidates"]["ordinary"]})

    from concurrent.futures import ThreadPoolExecutor

    while pending and time.monotonic() < deadline:
        batch, pending = pending[:6], pending[6:]
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            outcomes = list(pool.map(lambda a: (a, *_features_for(client, a)), batch))
        for address, status, features, capped in outcomes:
            state["results"][address] = {
                "label": labels[address],
                "status": status,
                "features": features,
                "censored": bool(capped),
                "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "source": "blockscout:eth",
            }
        STATE.write_text(json.dumps(state))
        print(f"batch done: {len(state['results'])} attempted, {len(pending)} pending", flush=True)
    STATE.write_text(json.dumps(state))

    counts = {"scam": [0, 0], "ordinary": [0, 0]}
    for address, row in state["results"].items():
        key = "scam" if row["label"] == 1 else "ordinary"
        counts[key][0] += 1
        if row["status"] == "usable":
            counts[key][1] += 1
    print(json.dumps({"attempted_scam": counts["scam"][0], "usable_scam": counts["scam"][1],
                      "attempted_ordinary": counts["ordinary"][0], "usable_ordinary": counts["ordinary"][1],
                      "remaining_candidates": len(pending)}, indent=2))

    if args.write:
        rows = [
            {"address": address, "label": row["label"], "source": "scamsniffer" if row["label"] else "token_holders",
             "retrieved_at": row["retrieved_at"], "history_source": row.get("source", "blockscout:eth"),
             "censored": bool(row.get("censored")), "features": row["features"]}
            for address, row in sorted(state["results"].items()) if row["status"] == "usable"
        ]
        def _outcomes(label: int) -> dict:
            rows_for = [r for r in state["results"].values() if r["label"] == label]
            return {
                "attempted": len(rows_for),
                "usable": sum(1 for r in rows_for if r["status"] == "usable"),
                "empty": sum(1 for r in rows_for if r["status"] == "empty"),
                "error": sum(1 for r in rows_for if r["status"] == "error"),
            }

        payload = {
            "frozen_at": date.today().isoformat(),
            "outcomes": {"scam": _outcomes(1), "ordinary": _outcomes(0)},
            "censored": {
                "scam": sum(1 for r in rows if r["label"] == 1 and r["censored"]),
                "ordinary": sum(1 for r in rows if r["label"] == 0 and r["censored"]),
                "note": "Rows whose transfer list was cut at the page cap. Their activity is undercounted, "
                        "so they are scored but reported separately; the headline numbers exclude them.",
            },
            "coverage": (
                "Token-moving scams on Ethereum only. A labelled address with fewer than two ERC-20 "
                "transfers cannot be scored at all, and most blacklisted addresses are in that group, so "
                "this set is not a sample of scam wallets: it is a sample of scam wallets that moved tokens. "
                "A native-ETH-only scam wallet, or one on another chain, is outside what the model can say "
                "anything about, and a clean result on such a wallet is not evidence that it is clean."
            ),
            "seed": SEED + 11,
            "feature_schema_version": "cupel.ml.v2",
            "source": "ScamSniffer blacklist as scam side, Blockscout token holders as ordinary side, "
                      "both excluding every address the published build already used",
            "attempted": {"scam": counts["scam"][0], "ordinary": counts["ordinary"][0]},
            "usable": {"scam": counts["scam"][1], "ordinary": counts["ordinary"][1]},
            "note": "Frozen evaluation only. Never trained on. Attempted counts include addresses whose "
                    "history the explorer refused or returned too little of, which is why they differ from usable.",
            "rows": rows,
        }
        OUT.write_text(json.dumps(payload, indent=2) + "\n")
        print(f"wrote {OUT} with {len(rows)} rows")


if __name__ == "__main__":
    main()
