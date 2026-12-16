"""Build the training and evaluation rows for the risk model.

Stages, each resumable through the on-disk cache:

``positives``  sample the public scam list, fetch each wallet's ERC-20 transfer
               history, keep the features.
``negatives``  for each sampled positive, take a block from the middle of that
               wallet's active period, pick an ordinary externally owned
               account out of that block's transactions, and fetch its history.
               Era-matched and activity-matched, so the negative class is not
               "wallets from a different era" or "contracts".
``external``   fetch the two held-out sources (Etherscan hack alerts, OFAC
               sanctions). These never enter training.

Every row records where it came from, so a metric can always be traced back to
a label source and a block range.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.models.schemas import DecodedTransferEvent  # noqa: E402
from app.services.ml.features import build_profiles  # noqa: E402
from scripts.ml.blockscout import BlockscoutClient, BlockscoutError  # noqa: E402

LABEL_DIR = ROOT / "app" / "data" / "ml" / "labelled"
BUILD_DIR = Path("/tmp/cupel-ml-build")
CACHE_DIR = Path("/tmp/cupel-ml-cache")
SEED = 20261215
MIN_TRANSFERS = 4
MAX_PAGES = 2
WINDOW_BLOCKS = 5


def to_event(item: dict) -> DecodedTransferEvent | None:
    """Map one Blockscout token-transfer row onto the app's event model."""

    token = item.get("token") or {}
    total = item.get("total") or {}
    sender = (item.get("from") or {}).get("hash")
    recipient = (item.get("to") or {}).get("hash")
    if not (sender and recipient and total.get("value") is not None):
        return None
    decimals = int(token.get("decimals") or 0)
    raw_value = int(total["value"])
    return DecodedTransferEvent(
        contract_address=str(token.get("address_hash") or "0x" + "0" * 40),
        event_type="erc20_transfer",
        asset_standard="ERC20",
        from_address=sender,
        to_address=recipient,
        value_raw=max(raw_value, 0),
        amount=raw_value / (10**decimals) if decimals else float(raw_value),
        token_symbol=str(token.get("symbol") or "UNKNOWN"),
        decimals=decimals,
        block_number=int(item["block_number"]),
        block_timestamp=_epoch(item.get("timestamp")),
        tx_hash=str(item.get("transaction_hash") or ""),
        log_index=int(item.get("log_index") or 0),
    )


def _epoch(value: str | None) -> int:
    if not value:
        return 0
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return int(parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp())


def busiest_window(events: list, window_blocks: int) -> list:
    """The slice of a wallet's history a case would actually see.

    A case scans a handful of blocks. Training on a wallet's whole history and
    serving on a five-block slice is a mismatch that makes every count feature
    mean something different at training time than at scoring time.
    """

    if window_blocks <= 0 or not events:
        return events
    by_block: dict[int, list] = {}
    for event in events:
        by_block.setdefault(event.block_number, []).append(event)
    ordered = sorted(by_block)
    best_start, best_count = ordered[0], -1
    for start in ordered:
        count = sum(len(by_block[block]) for block in ordered if 0 <= block - start < window_blocks)
        if count > best_count:
            best_start, best_count = start, count
    return [event for block in ordered if 0 <= block - best_start < window_blocks for event in by_block[block]]


def wallet_row(
    address: str,
    transfers: list[dict],
    label: int,
    source: str,
    *,
    censored: bool = False,
    lifetime: int | None = None,
    window_blocks: int = 0,
) -> dict | None:
    events = [event for event in (to_event(item) for item in transfers) if event is not None]
    if len(events) < MIN_TRANSFERS:
        return None
    observed = len(events)
    full_blocks = [event.block_number for event in events]
    full_age_days = (max(full_blocks) - min(full_blocks)) * 12.0 / 86_400.0 if full_blocks else 0.0
    # Blockscout's counter is occasionally zero for a wallet that plainly has a
    # history. Never claim a wallet has less history than we fetched, and never
    # invent more than the counter says.
    if lifetime is not None:
        lifetime = max(int(lifetime), observed)
    events = busiest_window(events, window_blocks)
    profiles = build_profiles(
        events,
        lifetime_transfers={address.lower(): lifetime} if lifetime else None,
        account_age_days={address.lower(): full_age_days},
    )
    profile = profiles.get(address.lower())
    if profile is None:
        return None
    return {
        "address": address.lower(),
        "label": label,
        "source": source,
        "transfers": len(events),
        "lifetime_transfers": lifetime,
        "window_blocks": window_blocks,
        "censored": censored,
        "first_block": profile.first_block,
        "last_block": profile.last_block,
        "features": profile.features,
    }


class Rows:
    """Append-only JSONL of finished rows, deduplicated by address."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.seen = set()
        if path.exists():
            for line in path.read_text().splitlines():
                if line.strip():
                    self.seen.add(json.loads(line)["address"])

    def add(self, row: dict | None) -> bool:
        if row is None or row["address"] in self.seen:
            return False
        self.seen.add(row["address"])
        with self.path.open("a") as handle:
            handle.write(json.dumps(row) + "\n")
        return True

    def __len__(self) -> int:
        return len(self.seen)


def load_labels(name: str) -> dict:
    return json.loads((LABEL_DIR / f"{name}.json").read_text())


def all_known_addresses() -> set[str]:
    known: set[str] = set()
    for path in LABEL_DIR.glob("*.json"):
        known.update(json.loads(path.read_text()).get("addresses") or [])
    return known


def sample(addresses: list[str], count: int, seed: int) -> list[str]:
    ordered = sorted(addresses)
    rng = random.Random(seed)
    rng.shuffle(ordered)
    return ordered[:count]


def build_positives(client: BlockscoutClient, rows: Rows, wanted: int, budget: float) -> None:
    labels = load_labels("scamsniffer")
    candidates = sample(labels["addresses"], wanted, SEED)
    deadline = time.monotonic() + budget
    for index, address in enumerate(candidates, start=1):
        if time.monotonic() > deadline:
            print(f"positives: budget reached at {index}/{len(candidates)} ({len(rows)} rows)")
            return
        if address in rows.seen:
            continue
        try:
            transfers, has_more = client.token_transfers_capped(address, max_pages=MAX_PAGES)
            counters = client.lifetime_counters(address)
        except BlockscoutError as exc:
            print(f"positives: {address}: {exc}")
            continue
        rows.add(
            wallet_row(address, transfers, 1, "scamsniffer", censored=has_more, lifetime=counters.get("token_transfers"), window_blocks=WINDOW_BLOCKS)
        )
        if index % 40 == 0:
            print(f"positives: {index}/{len(candidates)} scanned, {len(rows)} rows, {client.requests} requests")
    print(f"positives: done, {len(rows)} rows, {client.requests} requests, {client.cache_hits} cache hits")


def _pick_eoas(txs: list[dict], excluded: set[str], limit: int = 6) -> list[str]:
    """Ordinary externally owned accounts in one block's transactions.

    Contracts, named entities and anything on a known list are skipped: the
    negative class is meant to be "an ordinary wallet doing ordinary things",
    not "an exchange hot wallet".
    """

    picked: list[str] = []
    for tx in txs:
        for side in ("to", "from"):
            party = tx.get(side) or {}
            address = str(party.get("hash") or "").lower()
            if len(address) != 42 or address in excluded or address in picked:
                continue
            if party.get("is_contract"):
                continue
            if party.get("name") or (party.get("metadata") or {}).get("tags"):
                continue
            if party.get("public_tags"):
                continue
            picked.append(address)
            if len(picked) >= limit:
                return picked
    return picked


def build_negatives(client: BlockscoutClient, rows: Rows, wanted: int, budget: float) -> None:
    positives = [json.loads(line) for line in (BUILD_DIR / "positives.jsonl").read_text().splitlines() if line.strip()]
    excluded = all_known_addresses() | {row["address"] for row in positives}
    rng = random.Random(SEED + 1)
    deadline = time.monotonic() + budget
    attempts = 0
    while len(rows) < wanted and time.monotonic() < deadline:
        positive = positives[attempts % len(positives)]
        attempts += 1
        low, high = positive["first_block"], positive["last_block"]
        block = rng.randint(min(low, high), max(low, high))
        try:
            txs = client.block_transactions(block)
        except BlockscoutError as exc:
            print(f"negatives: block {block}: {exc}")
            continue
        for address in _pick_eoas(txs, excluded):
            if time.monotonic() > deadline or len(rows) >= wanted:
                break
            if address in rows.seen:
                continue
            excluded.add(address)
            try:
                transfers, has_more = client.token_transfers_capped(address, max_pages=MAX_PAGES)
                counters = client.lifetime_counters(address)
            except BlockscoutError as exc:
                print(f"negatives: {address}: {exc}")
                continue
            rows.add(
                wallet_row(address, transfers, 0, "ordinary_eoa", censored=has_more, lifetime=counters.get("token_transfers"), window_blocks=WINDOW_BLOCKS)
            )
        if len(rows) % 25 == 0:
            print(f"negatives: {len(rows)}/{wanted} rows, {client.requests} requests")
    print(f"negatives: done, {len(rows)} rows, {client.requests} requests, {client.cache_hits} cache hits")


# Widely held ERC-20s. Holders deep in these lists are ordinary wallets that
# happen to hold a token, not wallets picked for being active, which is the
# property the block-participant sample could not offer.
HOLDER_TOKENS: tuple[tuple[str, str], ...] = (
    ("0xdac17f958d2ee523a2206206994597c13d831ec7", "USDT"),
    ("0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", "USDC"),
    ("0x514910771af9ca656af840dff83e8264ecf986ca", "LINK"),
    ("0x1f9840a85d5af5bf1d1762f925bdaddc4201f984", "UNI"),
    ("0x6b175474e89094c44da98b954eedeac495271d0f", "DAI"),
    ("0x95ad61b0a150d79219dcf64e1e6cc01f0b64c4ce", "SHIB"),
)


def fetch_many(client: BlockscoutClient, addresses: list[str], *, workers: int = 4) -> list[tuple]:
    """Fetch several wallets' histories at once.

    Sequential fetching is the whole cost of building this dataset, and the
    public API tolerates a few parallel readers. Failures are returned as None
    rather than raised, so one dead address does not sink a run.
    """

    from concurrent.futures import ThreadPoolExecutor

    def one(address: str):
        try:
            transfers, has_more = client.token_transfers_capped(address, max_pages=MAX_PAGES)
            counters = client.lifetime_counters(address)
        except BlockscoutError as exc:
            print(f"fetch {address}: {exc}")
            return address, None, False, None
        return address, transfers, has_more, counters.get("token_transfers")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, addresses))


args_workers = [4]


def build_holders(client: BlockscoutClient, rows: Rows, wanted: int, budget: float) -> None:
    """Ordinary token holders, sampled away from the exchange-heavy top of the list."""

    excluded = all_known_addresses() | set(rows.seen)
    deadline = time.monotonic() + budget
    for token, symbol in HOLDER_TOKENS:
        if len(rows) >= wanted or time.monotonic() > deadline:
            break
        try:
            holders = client.token_holders(token, pages=4, start_page=3)
        except BlockscoutError as exc:
            print(f"holders {symbol}: {exc}")
            continue
        candidates = []
        for item in holders:
            party = item.get("address") or {}
            address = str(party.get("hash") or "").lower()
            if len(address) != 42 or address in excluded:
                continue
            if party.get("is_contract"):
                continue
            if party.get("name") or (party.get("metadata") or {}).get("tags") or party.get("public_tags"):
                continue
            candidates.append(address)
        print(f"holders {symbol}: {len(candidates)} ordinary candidates from {len(holders)} holders")
        pending = [address for address in candidates if address not in rows.seen]
        pending = pending[: max(0, wanted - len(rows))]
        for address, transfers, has_more, lifetime in fetch_many(client, pending, workers=args_workers[0]):
            if transfers is None:
                continue
            rows.add(
                wallet_row(address, transfers, 0, "ordinary_holder", censored=has_more, lifetime=lifetime, window_blocks=WINDOW_BLOCKS)
            )
        print(f"holders {symbol}: {len(rows)} rows so far")
    print(f"holders: done, {len(rows)} rows, {client.requests} requests, {client.cache_hits} cache hits")


def build_external(client: BlockscoutClient, budget: float) -> None:
    deadline = time.monotonic() + budget
    for source, label, wanted in (
        ("etherscan_hack_alerts", 1, 150),
        ("ofac_sanctions", 1, 200),
    ):
        rows = Rows(BUILD_DIR / f"external-{source}.jsonl")
        labels = load_labels(source)
        candidates = sample(labels["addresses"], wanted, SEED + 2)
        pending = [address for address in candidates if address not in rows.seen]
        if time.monotonic() > deadline:
            print(f"external {source}: budget reached, {len(rows)} rows")
            break
        for address, transfers, has_more, lifetime in fetch_many(client, pending, workers=args_workers[0]):
            if transfers is None:
                continue
            rows.add(
                wallet_row(address, transfers, label, source, censored=has_more, lifetime=lifetime, window_blocks=WINDOW_BLOCKS)
            )
        print(f"external {source}: {len(rows)} rows")
        if time.monotonic() > deadline:
            return


def main() -> None:
    global WINDOW_BLOCKS
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=["positives", "negatives", "holders", "external"], required=True)
    parser.add_argument("--wanted", type=int, default=320)
    parser.add_argument("--budget-seconds", type=float, default=90.0)
    parser.add_argument("--pause", type=float, default=0.25)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument(
        "--window-blocks",
        type=int,
        default=WINDOW_BLOCKS,
        help="blocks per scoring window; 0 means a wallet's whole history",
    )
    args = parser.parse_args()
    WINDOW_BLOCKS = args.window_blocks

    args_workers[0] = max(1, args.workers)
    client = BlockscoutClient(CACHE_DIR / "blockscout", pause=args.pause)
    if args.stage == "positives":
        build_positives(client, Rows(BUILD_DIR / "positives.jsonl"), args.wanted, args.budget_seconds)
    elif args.stage == "negatives":
        build_negatives(client, Rows(BUILD_DIR / "negatives.jsonl"), args.wanted, args.budget_seconds)
    elif args.stage == "holders":
        build_holders(client, Rows(BUILD_DIR / "negatives-holders.jsonl"), args.wanted, args.budget_seconds)
    else:
        build_external(client, args.budget_seconds)


if __name__ == "__main__":
    main()
