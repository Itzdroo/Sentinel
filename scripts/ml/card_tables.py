"""Render the model card's measured tables from data, never by hand.

Three scripts produce the numbers behind the card: ``evaluate.py`` for the
external validation, ``diagnose.py`` for the activity control and
``compare_models.py`` for the tree comparison. Each used to print JSON that
somebody transcribed into the card, and one of those transcriptions had already
drifted from the artifact it described.

Each producer now writes its payload to ``app/data/ml/models/card/<section>.json``
and rewrites the matching table in ``MODEL_CARD.md`` between that section's
markers. The JSON is what the guard test compares the card against, so a card
that disagrees with its data fails the build instead of shipping.

Regenerate every section with its producer:

    python scripts/ml/evaluate.py --write-card
    python scripts/ml/diagnose.py --write-card
    python scripts/ml/compare_models.py --write-card
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CARD = ROOT / "app" / "data" / "ml" / "MODEL_CARD.md"
DATA_DIR = ROOT / "app" / "data" / "ml" / "models" / "card"


def markers(name: str) -> tuple[str, str]:
    return f"<!-- generated:{name} -->", f"<!-- /generated:{name} -->"


def _percent(value: float) -> str:
    return f"{float(value) * 100:.1f}%"


def render_external_validation(payload: dict) -> str:
    lines = [
        "| Set | Wallets | Mean score | Share in high band | Share in medium band |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in payload["rows"]:
        lines.append(
            f"| {row['label']} | {row['n']} | {row['mean_score']:.3f} "
            f"| {row['share_high_band']:.3f} | {row['share_medium_band']:.3f} |"
        )
    return "\n".join(lines)


def render_activity_control(payload: dict) -> str:
    bands = " / ".join(f"{value:.3f}" for value in payload["within_activity_band_auc"])
    return "\n".join(
        [
            "| Activity control | Value |",
            "| --- | --- |",
            f"| ROC AUC of transfer count on its own | {payload['activity_only_roc_auc']:.3f} |",
            f"| Model ROC AUC inside the activity bands | {payload['within_activity_mean']:.3f} |",
            f"| Band by band | {bands} |",
        ]
    )


def render_tree_comparison(payload: dict) -> str:
    lines = [
        "| Model | ROC AUC | PR AUC | Precision at 25 | Per-wallet explanation |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in payload["rows"]:
        lines.append(
            f"| {row['model']} | {row['roc_auc']:.3f} | {row['pr_auc']:.3f} "
            f"| {row['precision_at_25']:.3f} | {row['explainable']} |"
        )
    return "\n".join(lines)


def render_window_sweep(payload: dict) -> str:
    lines = [
        "| Scoring view | ROC AUC | PR AUC | scam in high band | ordinary in high band |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in payload["rows"]:
        lines.append(
            f"| {row['view']} | {row['roc_auc']:.4f} | {row['pr_auc']:.4f} "
            f"| {_percent(row['scam_high_band'])} | {_percent(row['ordinary_high_band'])} |"
        )
    return "\n".join(lines)


RENDERERS = {
    "external_validation": render_external_validation,
    "activity_control": render_activity_control,
    "tree_comparison": render_tree_comparison,
    "window_sweep": render_window_sweep,
}


def render(name: str, payload: dict) -> str:
    return RENDERERS[name](payload)


def inject(card_text: str, name: str, table: str) -> str:
    """Replace the body between a section's markers with ``table``."""

    start, end = markers(name)
    if start not in card_text or end not in card_text:
        raise ValueError(f"model card has no {name} markers")
    head, rest = card_text.split(start, 1)
    _, tail = rest.split(end, 1)
    return f"{head}{start}\n{table}\n{end}{tail}"


def write(name: str, payload: dict, *, card_path: Path | None = None) -> Path:
    """Persist the payload and rewrite the card table from it."""

    path = DATA_DIR / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    card = card_path or CARD
    card.write_text(inject(card.read_text(encoding="utf-8"), name, render(name, payload)), encoding="utf-8")
    return path


def load(name: str) -> dict | None:
    path = DATA_DIR / f"{name}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def check(card_text: str) -> list[str]:
    """Problems where a generated section disagrees with its data."""

    problems: list[str] = []
    for name in RENDERERS:
        start, end = markers(name)
        if start not in card_text or end not in card_text:
            problems.append(f"{name}: no markers in the model card")
            continue
        payload = load(name)
        if payload is None:
            continue
        stated = card_text.split(start, 1)[1].split(end, 1)[0].strip()
        if stated != render(name, payload):
            problems.append(f"{name}: card table does not match models/card/{name}.json")
    return problems
