"""The build manifest records what a dataset stage actually produced."""

from __future__ import annotations

import json

from scripts.ml import dataset


def test_manifest_records_rows_censored_and_labels(tmp_path, monkeypatch) -> None:
    label_dir = tmp_path / "labelled"
    label_dir.mkdir()
    (label_dir / "scamsniffer.json").write_text(
        json.dumps({"count": 3, "retrieved_at": "2026-12-17", "addresses": ["0x1", "0x2", "0x3"]})
    )
    monkeypatch.setattr(dataset, "LABEL_DIR", label_dir)

    output = tmp_path / "positives.jsonl"
    output.write_text(
        json.dumps({"address": "0x1", "censored": False})
        + "\n"
        + json.dumps({"address": "0x2", "censored": True})
        + "\n"
    )

    path = dataset.write_manifest(
        "positives", {"seed": 7}, [output], labels=("scamsniffer",), path=tmp_path / "manifest.json"
    )
    stage = json.loads(path.read_text())["stages"]["positives"]

    assert stage["params"] == {"seed": 7}
    assert stage["outputs"][0] == {"file": "positives.jsonl", "rows": 2, "censored": 1}
    assert stage["labels"]["scamsniffer"]["count"] == 3
    assert stage["labels"]["scamsniffer"]["retrieved_at"] == "2026-12-17"
    assert len(stage["labels"]["scamsniffer"]["sha256"]) == 64


def test_manifest_keeps_the_earlier_stages(tmp_path) -> None:
    output = tmp_path / "negatives.jsonl"
    output.write_text(json.dumps({"address": "0x9", "censored": False}) + "\n")
    path = tmp_path / "manifest.json"

    dataset.write_manifest("positives", {"seed": 1}, [output], path=path)
    dataset.write_manifest("negatives", {"seed": 2}, [output], path=path)

    stages = json.loads(path.read_text())["stages"]
    assert set(stages) == {"positives", "negatives"}
    assert stages["positives"]["params"] == {"seed": 1}
    assert stages["negatives"]["params"] == {"seed": 2}


def test_missing_label_file_is_skipped_not_fatal(tmp_path, monkeypatch) -> None:
    empty = tmp_path / "labelled"
    empty.mkdir()
    monkeypatch.setattr(dataset, "LABEL_DIR", empty)
    assert dataset.label_summary(["ofac_sanctions"]) == {}
