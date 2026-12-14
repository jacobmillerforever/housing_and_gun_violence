"""Snapshot selection and publication operate on declared inputs only."""
import hashlib
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "model"), str(ROOT / "scripts")]
import admin
import package_release


def test_admin_uses_matching_checkpoint_instead_of_last_filename(tmp_path):
    source = {"name": "universe", "id": "example", "time_field": "year"}
    plan = admin.Socrata(tmp_path, source, start=2026, end=2026)
    folder = tmp_path / "metadata/manifests/universe"
    folder.mkdir(parents=True)
    for run in ("chosen", "zzz"):
        (folder / f"{run}.json").write_text(json.dumps(dict(source="universe", run=run, scope=plan.scope)))
    with pytest.raises(ValueError, match="Several"):
        admin.saved_receipt(tmp_path, source, 2026)
    plan.checkpoint.parent.mkdir(parents=True)
    plan.checkpoint.write_text(json.dumps({"manifest": "metadata/manifests/universe/chosen.json"}))
    assert admin.saved_receipt(tmp_path, source, 2026)["run"] == "chosen"
    (folder / "chosen.json").write_text(json.dumps(dict(source="other", run="chosen", scope=plan.scope)))
    with pytest.raises(ValueError, match="differs"):
        admin.saved_receipt(tmp_path, source, 2026)


def test_index_checks_both_annual_files_against_the_source_lock(tmp_path, monkeypatch):
    root = tmp_path / "data/interim/research/cmap_training_sample_v1"
    hashes = {}
    for key, stem in (("geometry", "annual/plots_2023"), ("images", "images/committed_2023")):
        payload = key.encode()
        hashes[key] = hashlib.sha256(payload).hexdigest()
        (root / stem).parent.mkdir(parents=True)
        (root / f"{stem}.parquet").write_bytes(payload)
        (root / f"{stem}.json").write_text(json.dumps(dict(year=2023, rows=1, sha256=hashes[key])))
    monkeypatch.setattr(package_release, "imagery_lock",
                        lambda: dict(annual_sha256={"2023": hashes}, rows_per_year=1))
    files = package_release.image_index_files(tmp_path, 2023)
    (root / "annual/plots_2023.parquet").write_bytes(b"changed")
    with pytest.raises(ValueError, match="differs"):
        package_release.build(files, tmp_path / "archive.zip", tmp_path)
    (root / "annual/plots_2023.json").write_text(json.dumps(dict(year=2022, rows=1, sha256=hashes["geometry"])))
    with pytest.raises(ValueError, match="geometry"):
        package_release.image_index_files(tmp_path, 2023)
