"""How much of the ranking is just "how much this wallet transacts"?

A classifier fitted on scam wallets against block-sampled ordinary wallets can
score well by learning activity level alone: the ordinary wallets were caught
transacting, so they transact more. This script separates that from behaviour
that actually distinguishes scam wallets:

* ``activity_only`` - ROC AUC of the transfer count on its own, as a one-feature
  baseline.
* ``within_activity`` - ROC AUC of the full model computed inside activity
  bands. A model that only knows activity scores about 0.5 inside a band.
* ``matched`` - the model refitted after matching the negatives' activity
  spread to the positives'.

Run after ``dataset.py`` has built the rows.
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
from scripts.ml import metrics as M  # noqa: E402
from scripts.ml.train import BUILD_DIR, activity_matched, load_rows  # noqa: E402

CANDIDATE_FEATURES = {
    "activity_volume",
    "burst_ratio",
    "roundtrip_ratio",
    "sender_only_share",
    "out_in_ratio",
    "token_breadth",
    "value_retention",
    "same_block_ratio",
    "counterparty_breadth",
}


def matrix(rows: list[dict]) -> tuple[np.ndarray, np.ndarray]:
    X = np.array([[float(row["features"][name]) for name in FEATURE_NAMES] for row in rows])
    return X, np.array([int(row["label"]) for row in rows])


def fit_and_score(positives: list[dict], negatives: list[dict], *, matched: bool) -> dict:
    rows = positives + negatives
    if matched:
        rows = positives + activity_matched(negatives, positives)
    rows.sort(key=lambda row: row["address"])
    X, y = matrix(rows)
    train_idx, test_idx = M.stratified_split(y, 0.30, 11)
    Z_train, means, scales = M.standardise(X[train_idx])
    Z_test = (X[test_idx] - means) / scales
    y_train, y_test = y[train_idx], y[test_idx]

    chosen = [index for index, name in enumerate(FEATURE_NAMES) if name in CANDIDATE_FEATURES]
    weights, intercept = M.fit_logistic(Z_train[:, chosen], y_train, l2=1.0)
    scores = M.predict(weights, intercept, Z_test[:, chosen])

    activity_scores = X[test_idx][:, FEATURE_NAMES.index("activity_volume")]
    result = {
        "n_holdout": int(len(y_test)),
        "model_roc_auc": round(M.auc(y_test, scores), 4),
        "activity_only_roc_auc": round(M.auc(y_test, activity_scores), 4),
    }

    edges = np.quantile(activity_scores, [0.25, 0.5, 0.75])
    band_aucs = []
    for low, high in zip([-np.inf, *edges], [*edges, np.inf]):
        mask = (activity_scores >= low) & (activity_scores < high)
        if mask.sum() < 12 or y_test[mask].min() == y_test[mask].max():
            continue
        band_aucs.append(round(M.auc(y_test[mask], scores[mask]), 3))
    result["within_activity_band_auc"] = band_aucs
    result["within_activity_mean"] = round(float(np.mean(band_aucs)), 3) if band_aucs else None
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--write-card",
        action="store_true",
        help="rewrite the activity-control table in MODEL_CARD.md from these numbers",
    )
    args = parser.parse_args()
    positives = [row for row in load_rows([BUILD_DIR / "positives.jsonl"]) if not row.get("censored")]
    negatives = [
        row
        for row in load_rows([BUILD_DIR / "negatives.jsonl", BUILD_DIR / "negatives-holders.jsonl"])
        if not row.get("censored")
    ]
    print(f"uncensored rows: {len(positives)} positives, {len(negatives)} negatives")
    raw = fit_and_score(positives, negatives, matched=False)
    matched = fit_and_score(positives, negatives, matched=True)
    print(json.dumps({"raw": raw}, indent=2))
    print(json.dumps({"matched": matched}, indent=2))
    if args.write_card:
        from scripts.ml import card_tables

        path = card_tables.write(
            "activity_control",
            {
                "activity_only_roc_auc": matched["activity_only_roc_auc"],
                "within_activity_mean": matched["within_activity_mean"],
                "within_activity_band_auc": matched["within_activity_band_auc"],
            },
        )
        print(f"wrote {path} and the activity-control table in the model card")


if __name__ == "__main__":
    main()
