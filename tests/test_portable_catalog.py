"""Synthetic relocation fixtures. Keep the old records readable to catch silent fallbacks."""
import hashlib
import json

import duckdb
import pytest

from chicago_infill.portable_catalog import COUNTY, REVIEW, bind_v13, bind_views, review_paths


def record(db, path, marker):
    path.parent.mkdir(parents=True, exist_ok=True)
    db.sql(f"SELECT {marker} AS marker").write_parquet(str(path))


def test_v13_views_use_only_the_restored_manifest(tmp_path):
    release = tmp_path / "moved project's edition"
    catalog = release / "inputs/catalog.duckdb"
    catalog.parent.mkdir(parents=True)
    files = {}
    with duckdb.connect(str(catalog)) as db:
        old = tmp_path / "old.parquet"
        record(db, old, 0)
        for feed in COUNTY:
            db.read_parquet(str(old)).create_view(feed)
            relative = f"inputs/records/{feed}/run/part.parquet"
            record(db, release / relative, 1)
            files[relative] = {}
        extra = "inputs/records/values_geo_supplement_000/run/extra.parquet"
        record(db, release / extra, 2)
        files[extra] = {}
        record(db, release / "inputs/records/values/run/unlisted.parquet", 3)
        db.execute("CREATE TABLE permit_links AS SELECT 5 AS marker")
    counts = dict.fromkeys(COUNTY, 1)
    counts["values"] = 2
    (release / "manifest.json").write_text(json.dumps(dict(files=files, county=counts)))
    checksum = hashlib.sha256(catalog.read_bytes()).digest()
    with duckdb.connect(str(catalog), read_only=True) as db:
        bind_v13(db, release)
        assert db.sql('SELECT list(marker ORDER BY marker) FROM "values"').fetchone() == ([1, 2],)
        assert db.sql("SELECT marker FROM city_permits").fetchone() == (1,)
        assert db.sql("SELECT marker FROM permit_links").fetchone() == (5,)
    assert hashlib.sha256(catalog.read_bytes()).digest() == checksum
    (release / extra).unlink()
    with duckdb.connect(str(catalog), read_only=True) as db:
        assert db.sql('SELECT marker FROM "values"').fetchone() == (0,)
        with pytest.raises(FileNotFoundError):
            bind_v13(db, release)


def test_original_review_remaps_its_own_files(tmp_path):
    original = tmp_path / "old"
    root = tmp_path / "restored"
    catalog = root / REVIEW
    catalog.parent.mkdir(parents=True)
    paths = {name: f"data/interim/{name}/run/test.parquet" for name in COUNTY | {"city_land", "exempt"}}
    paths["annual"] = "output/residential-plots-v1/manifests/plots_2010.parquet"
    paths["cclba"] = "data/interim/research/vacancy_audit/cclba_transactions.parquet"
    with duckdb.connect(str(catalog)) as db:
        for name, rel in paths.items():
            record(db, original / rel, 0)
            record(db, root / rel, 1)
            literal = (original / rel).as_posix().replace("'", "''")
            db.execute(f"""CREATE VIEW "{name}" AS SELECT * FROM read_parquet('{literal}')""")
    metadata = dict(source_root=str(original), catalog=str(original / REVIEW), cclba_available=True)
    with duckdb.connect(str(catalog), read_only=True) as db:
        views = review_paths(db, catalog, metadata)
        assert metadata["source_root"] == str(root)
        assert metadata["catalog"] == str(catalog)
        bind_views(db, root, views)
        for name in paths:
            assert db.sql(f'SELECT marker FROM "{name}"').fetchone() == (1,)
