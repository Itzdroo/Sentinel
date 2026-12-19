"""Score a model on held-out and external label sets.

The question this answers is the one a claim has to survive: does a model that
separates its own holdout also light up wallets that were labelled by somebody
else, in a different process, at a different time?

Two baselines make the external numbers readable:

* the holdout's scam wallets, so "60% of hack-alert addresses score high" can be
  compared with "N% of known scam wallets score high";
* the holdout's ordinary wallets, so the same number can be read against the
  false-positive rate it costs.

Usage:
    python scripts/ml/evaluate.py                       # shipped artifact
    python scripts/ml/evaluate.py --model path/to.json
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
from scripts.ml.train import BUILD_DIR, HOLDOUT_FRACTION, HOLDOUT_SEED, load_rows  # noqa: E402

DEPLOYED = ROOT / "app" / "data" / "ml" / "risk_model.json"


def score_rows(model: RiskModel, rows: list[dict]) -> np.ndarray:
    return np.array(
        [model.score({name: float(row["features"][name]) for name in FEATURE_NAMES})[0] for row in rows]
    )


def describe(name: str, scores: np.ndarray, model: RiskModel) -> dict:
    if len(scores) == 0:
        return {"set": name, "n": 0}
    return {
        "set": name,
        "n": int(len(scores)),
        "mean_score": round(float(scores.mean()), 3),
        "median_score": round(float(np.median(scores)), 3),
        "share_high_band": round(float((scores >= model.high_band).mean()), 3),
        "share_medium_band": round(float((scores >= model.medium_band).mean()), 3),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=str(DEPLOYED))
    parser.add_argument(
        "--write-card",
        action="store_true",
        help="rewrite the external-validation table in MODEL_CARD.md from these numbers",
    )
    args = parser.parse_args()
    model = RiskModel.load(Path(args.model))
    print(f"model {model.version} bands high={model.high_band:.3f} medium={model.medium_band:.3f}")

    positives = [row for row in load_rows([BUILD_DIR / "positives.jsonl"]) if not row.get("censored")]
    negatives = [
        row
        for row in load_rows([BUILD_DIR / "negatives.jsonl", BUILD_DIR / "negatives-holders.jsonl"])
        if not row.get("censored")
    ]
    from scripts.ml.train import activity_matched  # local import: only needed for the matched view

    negatives = activity_matched(negatives, positives)
    rows = sorted(positives + negatives, key=lambda row: row["address"])
    y = np.array([int(row["label"]) for row in rows])
    _, test_idx = M.stratified_split(y, HOLDOUT_FRACTION, HOLDOUT_SEED)
    holdout = [rows[index] for index in test_idx]
    holdout_scam = [row for row in holdout if row["label"] == 1]
    holdout_ordinary = [row for row in holdout if row["label"] == 0]

    report = [
        describe("holdout: scam", score_rows(model, holdout_scam), model),
        describe("holdout: ordinary", score_rows(model, holdout_ordinary), model),
    ]

    for source in ("etherscan_hack_alerts", "ofac_sanctions"):
        path = BUILD_DIR / f"external-{source}.jsonl"
        if not path.exists():
            report.append({"set": f"external: {source}", "n": 0})
            continue
        external = [row for row in load_rows([path]) if not row.get("censored")]
        report.append(describe(f"external: {source}", score_rows(model, external), model))

    print(json.dumps(report, indent=2))

    if args.write_card:
        from scripts.ml import card_tables

        labels = {
            "holdout: scam": "Holdout scam wallets",
            "holdout: ordinary": "Holdout ordinary wallets",
            "external: etherscan_hack_alerts": 'Etherscan "Hack Alert" tags',
            "external: ofac_sanctions": "OFAC sanctioned addresses",
        }
        rows = [
            {
                "label": labels.get(entry["set"], entry["set"]),
                "n": entry["n"],
                "mean_score": entry["mean_score"],
                "share_high_band": entry["share_high_band"],
                "share_medium_band": entry["share_medium_band"],
            }
            for entry in report
            if entry.get("n")
        ]
        path = card_tables.write("external_validation", {"rows": rows})
        print(f"wrote {path} and the external-validation table in the model card")

    scam = score_rows(model, holdout_scam)
    ordinary = score_rows(model, holdout_ordinary)
    if len(scam) and len(ordinary):
        print(
            json.dumps(
                {
                    "holdout_roc_auc": round(M.auc(np.array([1] * len(scam) + [0] * len(ordinary)), np.concatenate([scam, ordinary])), 4),
                    "holdout_precision_at_5": round(M.precision_at_k(np.array([1] * len(scam) + [0] * len(ordinary)), np.concatenate([scam, ordinary]), min(5, len(scam) + len(ordinary))), 4),
                    "holdout_precision_at_10": round(M.precision_at_k(np.array([1] * len(scam) + [0] * len(ordinary)), np.concatenate([scam, ordinary]), min(10, len(scam) + len(ordinary))), 4),
                    "holdout_precision_at_25": round(M.precision_at_k(np.array([1] * len(scam) + [0] * len(ordinary)), np.concatenate([scam, ordinary]), min(25, len(scam) + len(ordinary))), 4),
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
