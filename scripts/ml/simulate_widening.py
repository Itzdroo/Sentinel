"""What widening the scoring view buys, measured on labelled wallets.

A case shows the model a handful of blocks. This compares the shipped artifact
scoring a wallet on that slice against the same artifact scoring it on the
wallet's wider history, on identical wallets and an identical split. It is the
evidence for the serving change; the numbers are the ones to quote, not the
sweep's.

Usage (after building rows at two window widths):
    python scripts/ml/simulate_widening.py --narrow /tmp/narrow.jsonl --wide /tmp/wide.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.services.ml.features import FEATURE_NAMES  # noqa: E402
from app.services.ml.model import RiskModel  # noqa: E402
from scripts.ml import metrics as M  # noqa: E402
from scripts.ml.train import DEPLOYED  # noqa: E402


def load(path: Path) -> dict[str, dict]:
    return {row["address"]: row for row in (json.loads(line) for line in path.read_text().splitlines() if line.strip())}


def scores(model: RiskModel, rows: list[dict]) -> np.ndarray:
    return np.array(
        [model.score({name: float(row["features"][name]) for name in FEATURE_NAMES})[0] for row in rows]
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--narrow", required=True)
    parser.add_argument("--wide", required=True)
    parser.add_argument("--model", default=str(DEPLOYED))
    args = parser.parse_args()

    narrow = load(Path(args.narrow))
    wide = load(Path(args.wide))
    shared = sorted(set(narrow) & set(wide))
    if not shared:
        raise SystemExit("no wallets in common between the two files")

    model = RiskModel.load(Path(args.model))
    labels = np.array([int(narrow[address]["label"]) for address in shared])
    _, test_idx = M.stratified_split(labels, 0.30, 11)
    holdout = [shared[index] for index in test_idx]
    y = np.array([int(narrow[address]["label"]) for address in holdout])

    report = {"wallets": len(shared), "holdout": len(holdout), "positives": int(y.sum())}
    for name, source in (("case window only", narrow), ("widened history", wide)):
        values = scores(model, [source[address] for address in holdout])
        report[name] = {
            "roc_auc": round(M.auc(y, values), 4),
            "pr_auc": round(M.average_precision(y, values), 4),
            "precision_at_25": round(M.precision_at_k(y, values, min(25, len(y))), 4),
            "recall_at_1pct_fpr": round(M.recall_at_fpr(y, values, 0.01), 4),
            "share_high_band": round(float((values >= model.high_band).mean()), 3),
        }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
