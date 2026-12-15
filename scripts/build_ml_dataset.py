"""Fetch public ERC-20 transfer history for the labelled wallets.

Writes the JSON that ``scripts/train_risk_model.py`` consumes. Uses the public
Blockscout API, so no key is needed; keep the request rate low.

Usage:
    python scripts/build_ml_dataset.py --out /tmp/sentinel-ml-dataset.json
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LABELS = ROOT / "app" / "data" / "ml" / "labelled_addresses.json"
API = "https://eth.blockscout.com/api/v2/addresses/{address}/token-transfers?type=ERC-20"


def fetch(address: str) -> list[dict]:
    request = urllib.request.Request(
        API.format(address=address),
        headers={"accept": "application/json", "user-agent": "sentinel-ml-dataset/0.1"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response).get("items") or []


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="/tmp/sentinel-ml-dataset.json")
    parser.add_argument("--pause", type=float, default=1.0, help="seconds between requests")
    parser.add_argument("--min-transfers", type=int, default=4)
    args = parser.parse_args()

    labels = json.loads(LABELS.read_text())
    rows = []
    for index, address in enumerate(labels["addresses"], start=1):
        try:
            transfers = fetch(address)
        except OSError as exc:
            print(f"{address}: {exc}")
            continue
        if len(transfers) >= args.min_transfers:
            rows.append({"address": address, "label": 1, "transfers": transfers})
        if index % 25 == 0:
            print(f"{index}/{len(labels['addresses'])} scanned, {len(rows)} usable")
        time.sleep(args.pause)
    Path(args.out).write_text(json.dumps(rows))
    print(f"wrote {args.out} with {len(rows)} wallets")


if __name__ == "__main__":
    main()
