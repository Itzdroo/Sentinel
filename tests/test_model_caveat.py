"""The shipped artifact's caveat, the model card and the README must agree.

The caveat travels inside the model file and is printed next to every ranked
list, so it is the one description of the model that a reader always sees. It
went stale once: it said the model had never been tested against an independent
source while the card and the README both reported that test. These checks fail
when the three drift apart again.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ARTIFACT = ROOT / "app" / "data" / "ml" / "risk_model.json"
CARD = ROOT / "app" / "data" / "ml" / "MODEL_CARD.md"
README = ROOT / "README.md"


@pytest.fixture(scope="module")
def artifact() -> dict:
    return json.loads(ARTIFACT.read_text())


def test_caveat_states_the_scoring_view(artifact: dict) -> None:
    caveat = artifact["caveat"]
    assert "transfer history" in caveat, "the caveat must say which view the score is measured on"
    assert "block window" in caveat, "the caveat must say the case window is not that view"


def test_caveat_numbers_come_from_the_artifact_metrics(artifact: dict) -> None:
    caveat = artifact["caveat"]
    roc = f"{artifact['metrics']['holdout_roc_auc']:.3f}"
    wallets = str(artifact["metrics"]["holdout_wallets"])
    assert roc in caveat
    assert wallets in caveat


def test_caveat_numbers_appear_in_the_card_and_the_readme(artifact: dict) -> None:
    caveat = artifact["caveat"]
    roc = f"{artifact['metrics']['holdout_roc_auc']:.3f}"
    wallets = str(artifact["metrics"]["holdout_wallets"])
    card = CARD.read_text()
    readme = README.read_text()
    assert roc in card and wallets in card, "the model card disagrees with the artifact's caveat"
    assert roc in readme and wallets in readme, "the README disagrees with the artifact's caveat"


def test_caveat_does_not_claim_the_model_is_unvalidated(artifact: dict) -> None:
    caveat = artifact["caveat"].lower()
    assert "not been validated" not in caveat
    assert "no external source" not in caveat


def test_versioned_copy_matches_the_deployed_artifact(artifact: dict) -> None:
    versioned = ROOT / "app" / "data" / "ml" / "models" / f"risk_model-{artifact['version']}.json"
    assert versioned.exists()
    assert json.loads(versioned.read_text()) == artifact


def test_manifest_reports_the_artifact_it_ships_with(artifact: dict) -> None:
    manifest = json.loads((ROOT / "app" / "data" / "ml" / "models" / "manifest.json").read_text())
    entry = next(item for item in manifest["models"] if item["version"] == artifact["version"])
    assert entry["holdout_roc_auc"] == pytest.approx(artifact["metrics"]["holdout_roc_auc"], abs=1e-4)
    assert entry["feature_schema_version"] == artifact["feature_schema_version"]
