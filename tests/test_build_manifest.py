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


def test_publish_copies_rows_and_pins_them_by_hash(tmp_path) -> None:
    build_dir = tmp_path / "build-out"
    build_dir.mkdir()
    rows = build_dir / "positives.jsonl"
    rows.write_text(
        json.dumps({"address": "0x1", "censored": False}) + "\n"
        + json.dumps({"address": "0x2", "censored": True}) + "\n"
    )
    (build_dir / "external-ofac_sanctions.jsonl").write_text(
        json.dumps({"address": "0x3", "censored": False}) + "\n"
    )

    target = tmp_path / "published"
    manifest = tmp_path / "build-manifest.json"
    manifest.write_text(json.dumps({"stages": {"positives": {"params": {"seed": 1}}}}))

    result = dataset.publish_build(
        build_dir=build_dir, target_dir=target, manifest_path=manifest
    )

    names = sorted(entry["file"] for entry in result["files"])
    assert names == ["build/external-ofac_sanctions.jsonl", "build/positives.jsonl"]
    assert (target / "positives.jsonl").read_bytes() == rows.read_bytes()
    assert (target / "build-manifest.json").exists()

    published = json.loads(manifest.read_text())
    positives = next(entry for entry in published["published"] if entry["file"].endswith("positives.jsonl"))
    assert positives["sha256"] == dataset._sha256(rows)
    assert positives["rows"] == 2
    assert positives["censored"] == 1
    assert published["stages"]["positives"]["params"] == {"seed": 1}


def test_publish_with_an_empty_build_dir_records_nothing(tmp_path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    result = dataset.publish_build(
        build_dir=empty, target_dir=tmp_path / "out", manifest_path=tmp_path / "m.json"
    )
    assert result["files"] == []


def test_build_dir_can_point_at_the_published_rows(tmp_path, monkeypatch) -> None:
    """A clean clone must be able to score the published rows with no copy step."""

    import importlib

    from scripts.ml import train

    monkeypatch.setenv("CUPEL_ML_BUILD", str(tmp_path))
    try:
        reloaded = importlib.reload(train)
        assert reloaded.BUILD_DIR == tmp_path
    finally:
        monkeypatch.delenv("CUPEL_ML_BUILD", raising=False)
        importlib.reload(train)
