import csv
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "model"), str(ROOT / "scripts"), str(ROOT / "paper")]
import admin
import package_release
import prepare_ownership


def test_replication_ownership_schema():
    expected = {
        "ownership_records_2025.csv": prepare_ownership.ACCOUNT_FIELDS,
        "wilcox_plots.csv": prepare_ownership.WILCOX_FIELDS,
        "public_seller_deeds.csv": ("pin", "doc_no", "sale_year", "seller_agency"),
    }
    for name, columns in expected.items():
        with (ROOT / "paper/replication/data" / name).open(encoding="utf-8", newline="") as stream:
            assert next(csv.reader(stream)) == list(columns)


def test_owner_type_preserves_agency_and_conflict_rules():
    classify = prepare_ownership.owner_type
    assert classify("CHICAGO HSING AUTHORTI") == "other_public"
    assert classify("CITY OF CHICAGO | UNKNOWN") == "city"
    assert classify("COUNTY OF COOK D/B/A COOK COUNTY LAND BANK AUTHORITY") == "county"
    assert classify("CITY OF CHICAGO | PRIVATE EXAMPLE") == "unknown"
    assert classify("TAXPAYER OF") == "unknown"


def test_packaging_preserves_previous_archive_if_an_input_changed(tmp_path):
    data = tmp_path / "paper.csv"
    data.write_bytes(b"released input\n")
    entry = ("paper/data.csv", data, hashlib.sha256(data.read_bytes()).hexdigest())
    archive = tmp_path / "edition.zip"
    package_release.build([entry], archive, tmp_path)
    original = archive.read_bytes()
    data.write_bytes(b"revised input\n")
    with pytest.raises(ValueError, match="differs"):
        package_release.build([entry], archive, tmp_path)
    assert archive.read_bytes() == original
    with ZipFile(archive) as packet:
        assert packet.namelist() == ["paper/data.csv"]
        assert packet.read("paper/data.csv") == b"released input\n"


def test_public_zip_uses_tagged_files_and_can_be_repacked(tmp_path, monkeypatch):
    repo = tmp_path / "study"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.org"]
    subprocess.run([*git, "init", "-q"], check=True)
    (repo / ".gitattributes").write_bytes((ROOT / ".gitattributes").read_bytes())
    for name in ["paper/replication", "experiments/pilot", "model"]:
        (repo / name).mkdir(parents=True)
    paper = repo / "paper/replication/result.txt"
    paper.write_bytes(b"frozen\n")
    frozen = {"result.txt": hashlib.sha256(paper.read_bytes()).hexdigest()}
    (repo / "paper/release.json").write_text(json.dumps({"files": frozen}))
    (repo / "experiments/README.md").write_text("How to explore")
    (repo / "experiments/pilot/work.py").write_text("idea = 1")
    (repo / "model/score.py").write_text("version = 1")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "First edition"], check=True)
    subprocess.run([*git, "tag", "paper-one"], check=True)
    paper.write_bytes(b"new draft\n")
    (repo / ".env").write_text("UNPUBLISHED=1")
    monkeypatch.setattr(package_release, "ROOT", repo)
    download = tmp_path / "study.zip"
    package_release.build_public(download, "paper-one")
    extracted = tmp_path / "extracted"
    with ZipFile(download) as archive:
        assert archive.read("paper/replication/result.txt") == b"frozen\n"
        assert "model/score.py" in archive.namelist()
        assert "experiments/README.md" in archive.namelist()
        assert "experiments/pilot/work.py" not in archive.namelist()
        assert ".env" not in archive.namelist()
        archive.extractall(extracted)
    monkeypatch.setattr(package_release, "ROOT", extracted)
    repacked = tmp_path / "repacked.zip"
    package_release.build_public(repacked)
    with ZipFile(repacked) as archive:
        assert archive.read("paper/replication/result.txt") == b"frozen\n"


def test_future_year_needs_rows_in_the_requested_partition(tmp_path):
    args = ["check", "--year", "2026", "--edition", "initial", "--source", "universe",
            "--runs", str(tmp_path)]
    assert admin.main(args) == 1
    manifests = tmp_path / "2026/initial/metadata/manifests/universe"
    manifests.mkdir(parents=True)
    receipt = {"source": "universe", "status": "complete_for_scope",
               "partitions": {"invalid_or_unknown_time": {"rows": 7}, "2026": {"rows": 0}}}
    path = manifests / "20270101.json"
    path.write_text(json.dumps(receipt))
    assert admin.main(args) == 1
    receipt["partitions"]["2026"]["rows"] = 5
    path.write_text(json.dumps(receipt))
    assert admin.main(args) == 0
