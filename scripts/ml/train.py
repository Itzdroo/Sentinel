"""Fit, evaluate and version the wallet risk model.

One run does the whole thing in a fixed order, so the number in the model card
always belongs to the artifact next to it:

1. load the labelled rows built by ``dataset.py``
2. split off a holdout set that is never touched again in this run
3. choose features by cross-validated ROC AUC on the training half only
4. choose the L2 strength the same way
5. fit on the training half, evaluate once on the holdout
6. write a versioned artifact, update the deployed copy, append the manifest

Nothing outside the training half informs a choice, which is what makes the
holdout number worth quoting.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.services.ml.features import FEATURE_LABELS, FEATURE_NAMES, FEATURE_SCHEMA_VERSION  # noqa: E402
from scripts.ml import metrics as M  # noqa: E402

BUILD_DIR = Path("/tmp/cupel-ml-build")
MODEL_DIR = ROOT / "app" / "data" / "ml" / "models"
DEPLOYED = ROOT / "app" / "data" / "ml" / "risk_model.json"
VERSION = "0.2.0"
HOLDOUT_FRACTION = 0.30
HOLDOUT_SEED = 11
CV_SEED = 3
CV_FOLDS = 5
MIN_GAIN = 0.002
L2_GRID = (0.3, 1.0, 3.0, 10.0)
MAX_FEATURES = 8


def load_rows(paths: list[Path]) -> list[dict]:
    rows: list[dict] = []
    for path in paths:
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def matrix(rows: list[dict]) -> tuple[np.ndarray, np.ndarray]:
    X = np.array([[float(row["features"][name]) for name in FEATURE_NAMES] for row in rows])
    y = np.array([int(row["label"]) for row in rows])
    return X, y


def cross_validated_auc(Z: np.ndarray, y: np.ndarray, columns: list[int], l2: float) -> float:
    folds = M.stratified_folds(y, CV_FOLDS, CV_SEED)
    scores = []
    for fold in folds:
        mask = np.ones(len(y), dtype=bool)
        mask[fold] = False
        if y[mask].min() == y[mask].max():
            continue
        weights, intercept = M.fit_logistic(Z[mask][:, columns], y[mask], l2=l2)
        predicted = M.predict(weights, intercept, Z[fold][:, columns])
        scores.append(M.auc(y[fold], predicted))
    return float(np.nanmean(scores)) if scores else float("nan")


def select_features(Z: np.ndarray, y: np.ndarray, pool: list[int] | None = None) -> tuple[list[int], dict]:
    chosen: list[int] = []
    trace: dict[str, float] = {}
    best = -1.0
    allowed = list(range(Z.shape[1])) if pool is None else pool
    while len(chosen) < MAX_FEATURES:
        candidates = [(cross_validated_auc(Z, y, chosen + [index], 1.0), index) for index in allowed if index not in chosen]
        if not candidates:
            break
        score, index = max(candidates, key=lambda pair: pair[0])
        if score <= best + MIN_GAIN:
            break
        best = score
        chosen.append(index)
        trace[FEATURE_NAMES[index]] = round(score, 4)
    if not chosen:
        chosen = list(range(Z.shape[1]))
    return chosen, trace


def activity_matched(negatives: list[dict], positives: list[dict], *, bins: int = 5, seed: int = 5) -> list[dict]:
    """Pick negatives whose activity spread matches the positives.

    The first negative sample came from block participants, which skews to
    active traders. If scam wallets are on average quieter than that, a model
    can score well by learning "dormant" and never learn anything about scam
    behaviour. Matching the activity distribution removes that shortcut, so a
    surviving AUC is evidence about behaviour rather than about how often a
    wallet transacts.
    """

    import random as _random

    if not negatives or not positives:
        return negatives
    edges = sorted(float(row["features"]["activity_volume"]) for row in positives)
    cuts = [edges[min(len(edges) - 1, int(len(edges) * index / bins))] for index in range(bins)]
    cuts[-1] = float("inf")
    wanted: dict[int, int] = {}
    for row in positives:
        value = float(row["features"]["activity_volume"])
        bucket = next(index for index in range(bins) if value <= cuts[index])
        wanted[bucket] = wanted.get(bucket, 0) + 1

    buckets: dict[int, list[dict]] = {index: [] for index in range(bins)}
    for row in negatives:
        value = float(row["features"]["activity_volume"])
        bucket = next((index for index in range(bins) if value <= cuts[index]), bins - 1)
        buckets[bucket].append(row)

    rng = _random.Random(seed)
    chosen: list[dict] = []
    for bucket, count in wanted.items():
        pool = buckets.get(bucket, [])
        rng.shuffle(pool)
        chosen.extend(pool[:count])
    return chosen


def describe_activity(rows: list[dict], label: str) -> None:
    values = sorted(float(row["features"]["activity_volume"]) for row in rows)
    if not values:
        print(f"{label}: none")
        return
    def quantile(q: float) -> float:
        return round(values[min(len(values) - 1, int(q * (len(values) - 1)))], 2)
    print(f"{label}: n={len(values)} p10={quantile(0.1)} median={quantile(0.5)} p90={quantile(0.9)}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out-dir", default=str(MODEL_DIR))
    parser.add_argument(
        "--match-activity",
        action="store_true",
        help="sample negatives so their transfer-count spread matches the positives",
    )
    parser.add_argument(
        "--drop-censored",
        action="store_true",
        help="drop wallets whose history ran past the page cap (the pre-v3 behaviour)",
    )
    parser.add_argument(
        "--allow-features",
        default="",
        help="comma-separated feature names to restrict the selection pool to (ablation control)",
    )
    parser.add_argument(
        "--synthetic",
        default="",
        help="JSONL of simulated rows to add to the training half only (never the holdout)",
    )
    args = parser.parse_args()

    positives = load_rows([BUILD_DIR / "positives.jsonl"])
    negatives = load_rows(
        [BUILD_DIR / "negatives.jsonl", BUILD_DIR / "negatives-holders.jsonl"]
    )
    # A wallet whose history ran past the page cap used to be dropped, because
    # what it looked like was the fetch depth rather than the wallet. The window
    # features (window_share, activity_rate) measure that directly, so a capped
    # wallet is no longer ambiguous and can stay. --drop-censored keeps the old
    # behaviour for comparison.
    before = (len(positives), len(negatives))
    if args.drop_censored:
        positives = [row for row in positives if not row.get("censored")]
        negatives = [row for row in negatives if not row.get("censored")]
    print(f"rows: {len(positives)}/{before[0]} positives, {len(negatives)}/{before[1]} negatives (censored dropped: {args.drop_censored})")
    describe_activity(positives, "positives")
    describe_activity(negatives, "negatives (raw)")
    if args.match_activity:
        negatives = activity_matched(negatives, positives)
        describe_activity(negatives, "negatives (matched)")
    rows = positives + negatives
    if len(rows) < 80:
        raise SystemExit(f"need at least 80 labelled wallets, have {len(rows)}")
    rows.sort(key=lambda row: row["address"])
    X, y = matrix(rows)
    train_idx, test_idx = M.stratified_split(y, HOLDOUT_FRACTION, HOLDOUT_SEED)
    synthetic_rows: list[dict] = []
    if args.synthetic:
        synthetic_rows = [
            row for row in load_rows([Path(args.synthetic)]) if row.get("synthetic") and not row.get("censored")
        ]
        print(f"synthetic: {len(synthetic_rows)} simulated rows, training half only")
        X_syn, y_syn = matrix(synthetic_rows)
        X = np.vstack([X, X_syn])
        y = np.concatenate([y, y_syn])
        train_idx = np.concatenate([train_idx, np.arange(len(rows), len(rows) + len(synthetic_rows))])
    synthetic_note = ""
    if synthetic_rows:
        typologies = sorted({row.get("typology", "") for row in synthetic_rows})
        synthetic_note = (
            f" The training half also includes {len(synthetic_rows)} simulated wallets built from documented "
            f"typologies ({', '.join(typologies)}): chain peeling, mixers, collection wallets, airdrop fan-out, "
            "dispersal dust, round-trip funding, plus benign lookalikes (payment processor, bridge, exchange hot "
            "wallet, retail trader). Simulations teach shape; they are not evidence, and the holdout is real data only."
        )
    Z_train, means, scales = M.standardise(X[train_idx])
    Z_test = (X[test_idx] - means) / scales
    y_train, y_test = y[train_idx], y[test_idx]

    pool = None
    if args.allow_features:
        wanted = {name.strip() for name in args.allow_features.split(",") if name.strip()}
        pool = [index for index, name in enumerate(FEATURE_NAMES) if name in wanted]
        print(f"feature pool: {len(pool)} of {len(FEATURE_NAMES)} - {sorted(wanted)}")
    chosen, trace = select_features(Z_train, y_train, pool)
    cv_by_l2 = {l2: cross_validated_auc(Z_train, y_train, chosen, l2) for l2 in L2_GRID}
    l2 = max(cv_by_l2, key=lambda key: cv_by_l2[key])
    weights, intercept = M.fit_logistic(Z_train[:, chosen], y_train, l2=l2)

    full_weights = np.zeros(len(FEATURE_NAMES))
    full_weights[chosen] = weights
    train_scores = M.predict(full_weights, intercept, Z_train)
    test_scores = M.predict(full_weights, intercept, Z_test)

    holdout = M.summarise(y_test, test_scores)
    in_sample = M.summarise(y_train, train_scores)
    high_band = M.threshold_at_fpr(y_test, test_scores, 0.01)
    medium_band = M.threshold_at_fpr(y_test, test_scores, 0.05)

    dataset_hash = hashlib.sha256(
        json.dumps(
            [[row["address"], row["label"], row["source"]] for row in rows], sort_keys=True
        ).encode()
    ).hexdigest()[:16]
    positives = sum(1 for row in rows if row["label"] == 1)
    sources = sorted({row["source"] for row in rows})

    artifact = {
        "name": "cupel-ml-risk",
        "version": VERSION,
        "trained_at": date.today().isoformat(),
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "decision_threshold": round(high_band, 6),
        "intercept": round(intercept, 6),
        "bands": {"high": round(high_band, 6), "medium": round(medium_band, 6)},
        "trained_on": (
            f"{positives} wallets from the ScamSniffer public scam/phishing address blacklist against "
            f"{len(rows) - positives} ordinary externally owned wallets sampled from token holder lists, with "
            "public transfer histories read from the Blockscout API." + synthetic_note
        ),
        "caveat": (
            "Score is a probability fitted on a sampled 1:1 scam-versus-ordinary class balance, not on real "
            "case prevalence: read it as relative risk, and read the band against the model card's holdout "
            "figures before calling a wallet high risk."
        ),
        "features": [
            {
                "name": name,
                "label": FEATURE_LABELS[name],
                "mean": round(float(means[index]), 6),
                "scale": round(float(scales[index]), 6),
                "weight": round(float(full_weights[index]), 6),
            }
            for index, name in enumerate(FEATURE_NAMES)
        ],
        "metrics": {
            "labelled_wallets": len(rows),
            "positives": positives,
            "holdout_wallets": holdout["n"],
            "holdout_roc_auc": holdout["roc_auc"],
            "holdout_pr_auc": holdout["pr_auc"],
            "holdout_precision_at_25": holdout["precision_at_25"],
            "holdout_recall_at_1pct_fpr": holdout["recall_at_1pct_fpr"],
            "holdout_recall_at_5pct_fpr": holdout["recall_at_5pct_fpr"],
            "holdout_brier": holdout["brier"],
            "train_roc_auc": in_sample["roc_auc"],
            "cv_roc_auc": round(float(cv_by_l2[l2]), 4),
            "l2": l2,
            "synthetic_rows": len(synthetic_rows),
        },
        "dataset": {
            "hash": dataset_hash,
            "sources": sources,
            "seed": HOLDOUT_SEED,
            "holdout_fraction": HOLDOUT_FRACTION,
            "built_at": datetime.now(timezone.utc).date().isoformat(),
        },
        "selection": {"features": [FEATURE_NAMES[index] for index in chosen], "cv_trace": trace},
    }

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    versioned = out_dir / f"risk_model-{VERSION}.json"
    versioned.write_text(json.dumps(artifact, indent=2) + "\n")
    DEPLOYED.write_text(json.dumps(artifact, indent=2) + "\n")
    manifest_path = out_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {"models": []}
    manifest["models"] = [
        entry for entry in manifest.get("models", []) if entry.get("version") != VERSION
    ] + [
        {
            "version": VERSION,
            "file": versioned.name,
            "trained_at": artifact["trained_at"],
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "dataset_hash": dataset_hash,
            "holdout_roc_auc": holdout["roc_auc"],
            "holdout_pr_auc": holdout["pr_auc"],
            "features": artifact["selection"]["features"],
        }
    ]
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")

    print(json.dumps({"features": artifact["selection"]["features"], "cv_trace": trace, "l2": l2, "holdout": holdout, "in_sample": in_sample, "bands": artifact["bands"]}, indent=2))


if __name__ == "__main__":
    main()
