"""Does a heavier model family beat the logistic one on this data?

The shipped model is logistic because every score has to decompose into the
features that produced it. That is a real cost, and it is only worth paying if
the alternative is not clearly better. This script fits the same data with the
same split and the same selection budget and reports the difference.

Needs scikit-learn and lightgbm (see ``requirements-ml.txt``); the shipped
pipeline does not.

Usage:
    python scripts/ml/compare_models.py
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
from scripts.ml.train import BUILD_DIR, HOLDOUT_FRACTION, HOLDOUT_SEED, activity_matched, load_rows  # noqa: E402

SHIPPED_FEATURES = {
    "value_retention",
    "burst_ratio",
    "same_block_ratio",
    "counterparty_breadth",
    "token_breadth",
    "activity_volume",
}


def data() -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    positives = [row for row in load_rows([BUILD_DIR / "positives.jsonl"]) if not row.get("censored")]
    negatives = [
        row
        for row in load_rows([BUILD_DIR / "negatives.jsonl", BUILD_DIR / "negatives-holders.jsonl"])
        if not row.get("censored")
    ]
    negatives = activity_matched(negatives, positives)
    rows = sorted(positives + negatives, key=lambda row: row["address"])
    X = np.array([[float(row["features"][name]) for name in FEATURE_NAMES] for row in rows])
    y = np.array([int(row["label"]) for row in rows])
    train_idx, test_idx = M.stratified_split(y, HOLDOUT_FRACTION, HOLDOUT_SEED)
    return X[train_idx], y[train_idx], X[test_idx], y[test_idx]


def report(name: str, y_test: np.ndarray, scores: np.ndarray, *, explainable: str) -> dict:
    return {
        "model": name,
        "roc_auc": round(M.auc(y_test, scores), 4),
        "pr_auc": round(M.average_precision(y_test, scores), 4),
        "precision_at_25": round(M.precision_at_k(y_test, scores, min(25, len(y_test))), 4),
        "explainable": explainable,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--write-card",
        action="store_true",
        help="rewrite the tree-comparison table in MODEL_CARD.md from these numbers",
    )
    args = parser.parse_args()
    X_train, y_train, X_test, y_test = data()
    print(f"train {len(y_train)} ({int(y_train.sum())} scam), holdout {len(y_test)} ({int(y_test.sum())} scam)")

    results = []

    Z_train, means, scales = M.standardise(X_train)
    Z_test = (X_test - means) / scales
    chosen = [index for index, name in enumerate(FEATURE_NAMES) if name in SHIPPED_FEATURES]
    weights, intercept = M.fit_logistic(Z_train[:, chosen], y_train, l2=0.3)
    results.append(
        report(
            "logistic (shipped)",
            y_test,
            M.predict(weights, intercept, Z_test[:, chosen]),
            explainable="exact per-feature log-odds",
        )
    )

    try:
        import lightgbm as lgb

        for depth in (2, 3):
            model = lgb.LGBMClassifier(
                n_estimators=200,
                max_depth=depth,
                num_leaves=2 ** depth,
                learning_rate=0.05,
                subsample=0.9,
                colsample_bytree=0.9,
                min_child_samples=15,
                random_state=7,
                verbose=-1,
            )
            model.fit(X_train, y_train)
            results.append(
                report(
                    f"lightgbm depth={depth}",
                    y_test,
                    model.predict_proba(X_test)[:, 1],
                    explainable="SHAP additive, exact for the trees, harder to explain to an investigator",
                )
            )
    except ImportError:
        results.append({"model": "lightgbm", "skipped": "lightgbm not installed"})

    try:
        from sklearn.ensemble import RandomForestClassifier

        forest = RandomForestClassifier(
            n_estimators=400, min_samples_leaf=5, random_state=7, class_weight="balanced"
        )
        forest.fit(X_train, y_train)
        results.append(
            report(
                "random forest",
                y_test,
                forest.predict_proba(X_test)[:, 1],
                explainable="per-feature importances only, not per wallet",
            )
        )
    except ImportError:
        results.append({"model": "random forest", "skipped": "scikit-learn not installed"})

    print(json.dumps(results, indent=2))

    if args.write_card:
        from scripts.ml import card_tables

        rows = [row for row in results if "skipped" not in row]
        path = card_tables.write("tree_comparison", {"rows": rows})
        print(f"wrote {path} and the tree-comparison table in the model card")


if __name__ == "__main__":
    main()
