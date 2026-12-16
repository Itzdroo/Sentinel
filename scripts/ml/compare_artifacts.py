"""Same rows, same split, two artifacts: a real before-and-after.

Two numbers from two different samples are not a comparison. This scores an old
artifact and a new one on identical rows with an identical holdout, so the only
difference left is the model itself.

Usage:
    python scripts/ml/compare_artifacts.py --old app/data/ml/models/risk_model-0.2.0.json \
                                           --new app/data/ml/risk_model.json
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
from scripts.ml.train import BUILD_DIR, HOLDOUT_FRACTION, HOLDOUT_SEED, activity_matched, load_rows  # noqa: E402


def rows() -> list[dict]:
    positives = load_rows([BUILD_DIR / "positives.jsonl"])
    negatives = load_rows([BUILD_DIR / "negatives.jsonl", BUILD_DIR / "negatives-holders.jsonl"])
    negatives = activity_matched(negatives, positives)
    return sorted(positives + negatives, key=lambda row: row["address"])


def scorer_from_json(path: Path):
    """Score with an artifact directly, even if its schema differs from the code.

    The comparison exists precisely because the two models were built against
    different feature schemas, so the loader's schema gate has to be stepped
    around here and nowhere else.
    """

    payload = json.loads(path.read_text())
    rows_meta = payload["features"]
    intercept = float(payload.get("intercept", 0.0))

    def score(features: dict) -> float:
        logit = intercept
        for row in rows_meta:
            name = row["name"]
            if name not in features:
                continue
            logit += float(row["weight"]) * (float(features[name]) - float(row["mean"])) / (float(row["scale"]) or 1.0)
        return 1.0 / (1.0 + np.exp(-max(-60.0, min(60.0, logit))))

    return {
        "version": payload.get("version"),
        "schema": payload.get("feature_schema_version"),
        "score": score,
    }


def evaluate(model, rows_: list[dict]) -> dict:
    y = np.array([int(row["label"]) for row in rows_])
    _, test_idx = M.stratified_split(y, HOLDOUT_FRACTION, HOLDOUT_SEED)
    holdout = [rows_[index] for index in test_idx]
    if isinstance(model, dict):
        scores = np.array([model["score"](row["features"]) for row in holdout])
    else:
        scores = np.array(
            [model.score({name: float(row["features"][name]) for name in FEATURE_NAMES})[0] for row in holdout]
        )
    y_test = np.array([int(row["label"]) for row in holdout])
    return {
        "version": model["version"] if isinstance(model, dict) else model.version,
        "schema": model["schema"] if isinstance(model, dict) else model.feature_schema_version,
        "holdout_wallets": int(len(y_test)),
        "roc_auc": round(M.auc(y_test, scores), 4),
        "pr_auc": round(M.average_precision(y_test, scores), 4),
        "precision_at_25": round(M.precision_at_k(y_test, scores, min(25, len(y_test))), 4),
        "recall_at_1pct_fpr": round(M.recall_at_fpr(y_test, scores, 0.01), 4),
        "brier": round(M.brier(y_test, scores), 4),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--old", required=True)
    parser.add_argument("--new", required=True)
    args = parser.parse_args()
    rows_ = rows()
    report = {
        "rows": len(rows_),
        "positives": sum(1 for row in rows_ if row["label"] == 1),
        "old": evaluate(scorer_from_json(Path(args.old)), rows_),
        "new": evaluate(RiskModel.load(Path(args.new)), rows_),
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
