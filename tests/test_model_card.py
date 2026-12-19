"""The model card must describe the artifact that actually ships.

Every number the card states about the fitted model - the weights, the intercept,
the band cut-offs, the holdout metrics and the sample sizes - is read out of
``risk_model.json`` here and compared with the card text. The card is what an
investigator quotes when a flag has to be defended, so a weight table that has
drifted from the artifact is a defect, not a documentation nit.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CARD = ROOT / "app/data/ml/MODEL_CARD.md"
ARTIFACT = ROOT / "app/data/ml/risk_model.json"


def _card() -> str:
    return CARD.read_text(encoding="utf-8")


def _model() -> dict:
    return json.loads(ARTIFACT.read_text(encoding="utf-8"))


def _weight_table(card: str) -> dict[str, float]:
    """Feature name to stated weight, from the card's weight table."""

    rows = re.findall(r"^\|.*`([a-z_]+)`.*\|\s*([+-]?\d+\.\d+)\s*\|\s*$", card, re.M)
    return {name: float(value) for name, value in rows}


def test_weight_table_lists_exactly_the_weighted_features() -> None:
    model = _model()
    stated = _weight_table(_card())
    expected = {
        row["name"]: round(row["weight"], 3)
        for row in model["features"]
        if row["weight"]
    }
    assert stated == expected


def test_intercept_and_bands_match_the_artifact() -> None:
    model = _model()
    card = _card()
    assert f"Intercept {model['intercept']:+.3f}" in card
    assert f"high** at score >= {model['bands']['high']:.3f}" in card
    assert f"medium** at score >= {model['bands']['medium']:.3f}" in card


def test_holdout_metrics_match_the_artifact() -> None:
    metrics = _model()["metrics"]
    card = _card()
    assert f"| ROC AUC | {metrics['holdout_roc_auc']:.3f} |" in card
    assert f"| PR AUC | {metrics['holdout_pr_auc']:.3f} |" in card
    assert f"| Precision at 25 | {metrics['holdout_precision_at_25']:.3f} |" in card
    assert f"| Recall at 1% FPR | {metrics['holdout_recall_at_1pct_fpr']:.3f} |" in card
    assert f"| Recall at 5% FPR | {metrics['holdout_recall_at_5pct_fpr']:.3f} |" in card
    assert f"| Brier | {metrics['holdout_brier']:.3f} |" in card
    assert f"{metrics['cv_roc_auc']:.3f}" in card


def test_sample_sizes_match_the_artifact() -> None:
    metrics = _model()["metrics"]
    card = _card()
    assert f"{metrics['labelled_wallets']} labelled wallets" in card
    assert f"Holdout ({metrics['holdout_wallets']} wallets" in card
    assert f"{metrics['positives']} scam/phishing wallets" in card
    # The pre-rebuild sample sizes must not reappear.
    assert "295 wallets" not in card
    assert "89 of them held out" not in card


def _card_tables():
    sys.path.insert(0, str(ROOT))
    from scripts.ml import card_tables

    return card_tables


def test_every_measured_section_is_marked_generated() -> None:
    """A table that came out of a script must be marked, not hand-edited."""

    tables = _card_tables()
    card = _card()
    for name in tables.RENDERERS:
        start, end = tables.markers(name)
        assert start in card, f"{name}: missing opening marker"
        assert end in card, f"{name}: missing closing marker"


def test_every_measured_section_has_its_data() -> None:
    tables = _card_tables()
    missing = [name for name in tables.RENDERERS if tables.load(name) is None]
    assert missing == [], f"no data under models/card for {missing}"


def test_marked_sections_match_their_data() -> None:
    """The card is rendered from the JSON, so the two cannot disagree."""

    tables = _card_tables()
    assert tables.check(_card()) == []
