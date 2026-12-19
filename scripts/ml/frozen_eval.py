"""Score the frozen evaluation set with the shipped artifact.

The frozen set is fixed on disk, so this is the one measurement that does not
move when the sample is rebuilt: the artifact is loaded as deployed and the rows
are scored as published, with no refit and no holdout split.

    python scripts/ml/frozen_eval.py
    python scripts/ml/frozen_eval.py --json

Precision at the top is the headline. An investigator reads the first handful of
wallets in the ranking, so the question that matters is how many of those are
actually scam, not how the score behaves across the whole population.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.services.ml.model import RiskModel  # noqa: E402


DEPLOYED = ROOT / "app" / "data" / "ml" / "risk_model.json"
FROZEN = ROOT / "app" / "data" / "ml" / "frozen_set.json"


def _auc(pairs: list[tuple[float, int]]) -> float:
    """ROC AUC by rank, ties averaged, no dependency on a stats package."""

    ordered = sorted(pairs, key=lambda pair: pair[0])
    ranks: dict[float, list[int]] = {}
    for index, (score, _label) in enumerate(ordered, start=1):
        ranks.setdefault(score, []).append(index)
    positive_rank_sum = 0.0
    positives = 0
    for score, label in ordered:
        if label != 1:
            continue
        positions = ranks[score]
        positive_rank_sum += sum(positions) / len(positions)
        positives += 1
    negatives = len(ordered) - positives
    if positives == 0 or negatives == 0:
        return float("nan")
    return (positive_rank_sum - positives * (positives + 1) / 2) / (positives * negatives)


def _average_precision(ranked: list[tuple[float, int]]) -> float:
    hits = 0
    total = 0.0
    for index, (_score, label) in enumerate(ranked, start=1):
        if label != 1:
            continue
        hits += 1
        total += hits / index
    positives = sum(1 for _score, label in ranked if label == 1)
    return total / positives if positives else float("nan")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=str(DEPLOYED))
    parser.add_argument("--frozen", default=str(FROZEN))
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--include-censored",
        action="store_true",
        help="score the rows whose history was cut at the page cap too; their activity is undercounted",
    )
    args = parser.parse_args()

    model = RiskModel.load(Path(args.model))
    payload = json.loads(Path(args.frozen).read_text())
    rows = payload["rows"]
    censored_rows = [row for row in rows if row.get("censored")]
    if not args.include_censored:
        # A truncated history looks less busy than it is, which is why the
        # training build drops these rows. Scoring them here would mix a fetch
        # artefact into the headline number.
        rows = [row for row in rows if not row.get("censored")]
    scored = [(model.score(row["features"])[0], int(row["label"])) for row in rows]
    ranked = sorted(scored, key=lambda pair: -pair[0])

    report: dict[str, object] = {
        "model_version": model.version,
        "frozen_at": payload.get("frozen_at"),
        "rows": len(rows),
        "scam": sum(1 for _score, label in scored if label == 1),
        "ordinary": sum(1 for _score, label in scored if label == 0),
        "roc_auc": round(_auc(scored), 4),
        "average_precision": round(_average_precision(ranked), 4),
        "base_rate": round(sum(1 for _s, label in scored if label == 1) / len(scored), 4),
        "censored_excluded": 0 if args.include_censored else len(censored_rows),
        "censored_total": len(censored_rows),
    }
    for k in (5, 10, 25, 50):
        top = ranked[:k]
        if len(top) < k:
            continue
        report[f"precision_at_{k}"] = round(sum(1 for _s, label in top if label == 1) / k, 3)
    bands = {"high": model.high_band, "medium": model.medium_band}
    for name, cut in bands.items():
        flagged = [(score, label) for score, label in scored if score >= cut]
        report[f"{name}_band_count"] = len(flagged)
        report[f"{name}_band_scam"] = sum(1 for _s, label in flagged if label == 1)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"shipped model {report['model_version']} on the frozen set of {report['rows']} rows "
              f"({report['scam']} scam / {report['ordinary']} ordinary, base rate {report['base_rate']})")
        for k in (5, 10, 25, 50):
            key = f"precision_at_{k}"
            if key in report:
                print(f"  precision@{k}: {report[key]}")
        print(f"  ROC AUC {report['roc_auc']}   average precision {report['average_precision']}")
        if report["censored_excluded"]:
            print(f"  ({report['censored_excluded']} of {report['censored_total']} censored rows excluded: "
                  "their history was cut at the page cap)")
        for name in bands:
            print(f"  {name} band: {report[name + '_band_count']} wallets, "
                  f"{report[name + '_band_scam']} of them scam")


if __name__ == "__main__":
    main()
