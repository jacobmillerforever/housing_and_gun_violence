"""Build V13 annual predictors and reviewed vectors from the pinned source tables."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import numpy as np
import pandas as pd
import pyarrow.parquet as pq


RESEARCH = Path("data/interim/research")
PRIMARY = RESEARCH / "homework_v10_full"
EXTRA = Path("output/vacancy-2025-five-inventories/features")
FROZEN = RESEARCH / "site_state_v13/inputs"
IMAGES = ([f"cmap_hidden_{i:03}" for i in range(192)] +
          [f"close_resnet_{i:03}" for i in range(512)] + ["close_image_available"])
ASSESSOR = ["residential_class_area_share", "vacant_class_area_share",
            "unambiguous_class_family_area_share", "any_positive_building_value",
            "largest_card_sqft", "newest_year_built"]
PHYSICAL = ["physical_assessor_matched", *("physical_" + c for c in ASSESSOR)]
SHARDS = 128


def _sha(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def _sources(root, physical):
    manifest = root / "model/release/tables.json"
    ready = root / FROZEN / "READY.json"
    frozen = root / FROZEN / "model_inputs.parquet"
    original = json.loads(manifest.read_bytes())
    lock = json.loads(ready.read_bytes())
    features, cats = lock["features"], lock["categorical"]
    base = features[:175]
    if (features != base + IMAGES + PHYSICAL or len(set(features)) != 887 or
            base[0] != "year" or not set(cats) <= set(base) or len(set(cats)) != 15):
        raise ValueError("Unexpected V13 feature schema")
    if _sha(physical) != lock["assessor_sha256"]:
        raise ValueError("Physical assessor database differs from V13")
    if _sha(frozen) != lock["files"][frozen.name] or pq.read_schema(frozen).names != ["plot_id", *features]:
        raise ValueError("V13 reviewed vectors or columns changed")
    sources = {manifest: _sha(manifest), ready: _sha(ready), frozen: lock["files"][frozen.name]}
    primary = root / PRIMARY
    paths = sorted((primary / "tabular").glob("shard=*/*.parquet"))
    if {p.relative_to(primary).as_posix() for p in paths} != {k for k in original if k.startswith("tabular/")}:
        raise ValueError("Primary predictor files disagree with the release manifest")
    parts = [[] for _ in range(SHARDS)]
    for path in paths:
        digest = _sha(path)
        if digest != original[path.relative_to(primary).as_posix()]:
            raise ValueError(f"Primary predictors changed at {path}")
        sources[path] = digest
        parts[int(path.parent.name.split("=")[1])].append(str(path))
    extra = sorted((root / EXTRA).glob("*.parquet"))
    if not all(parts) or not extra:
        raise ValueError("Missing predictor shards")
    for path in extra:
        sources[path] = _sha(path)
    for path in [*paths, *extra]:
        if pq.read_schema(path).names != ["plot_id", *base]:
            raise ValueError(f"Unexpected predictor columns at {path}")
    provenance = {p.relative_to(root).as_posix(): sha for p, sha in sources.items()}
    return dict(features=features, categorical=cats), parts, list(map(str, extra)), provenance


def _check_grid(con, shard):
    bad = con.execute("""
        WITH actual AS (
            SELECT plot_id, count(*) n, count(DISTINCT year) n_years,
                   min(year) lo, max(year) hi, bool_and(year = trunc(year)) whole
            FROM part GROUP BY plot_id
        ), expected AS (SELECT plot_id FROM roster WHERE shard = ?)
        SELECT plot_id FROM actual FULL JOIN expected USING (plot_id)
        WHERE expected.plot_id IS NULL OR actual.plot_id IS NULL OR n <> 16 OR n_years <> 16
           OR lo <> 2010 OR hi <> 2025 OR NOT whole LIMIT 1
    """, [shard]).fetchone()
    if bad:
        raise ValueError(f"Incomplete, duplicated or unexpected 2010-2025 plot history {bad[0]} in shard {shard}")


def _write_parts(con, inputs, parts, extra, cats):
    # Some supplemental histories replay paper plots. They must never supersede the released inputs.
    con.execute("""
        CREATE TEMP TABLE additions AS
        SELECT e.*, r.shard FROM read_parquet(?, hive_partitioning=false) e
        JOIN roster r USING (plot_id) WHERE NOT r.in_paper ORDER BY r.shard
    """, [extra])
    con.execute("""
        CREATE TEMP TABLE matches AS
        SELECT s.*, r.shard FROM site_year s JOIN roster r USING (plot_id) WHERE s.match_status = 'matched'
    """)
    categories = ", ".join(f"""coalesce(t."{c}", '__MISSING__') AS "{c}" """ for c in cats)
    physical = ", ".join(f"m.{col}::FLOAT AS physical_{col}" for col in ASSESSOR)
    folder = inputs / "tabular"
    folder.mkdir()
    for i, files in enumerate(parts):
        con.execute(f"""
            CREATE OR REPLACE TEMP TABLE part AS
            WITH t AS (
                SELECT * FROM read_parquet(?, hive_partitioning=false)
                UNION ALL SELECT * EXCLUDE (shard) FROM additions WHERE shard = ?
            )
            SELECT t.* REPLACE ({categories}),
                   (m.plot_id IS NOT NULL)::TINYINT AS physical_assessor_matched, {physical}
            FROM t LEFT JOIN matches m ON t.plot_id = m.plot_id AND t.year = m.year AND m.shard = ?
            ORDER BY t.plot_id, t.year
        """, [files, i, i])
        _check_grid(con, i)
        if i == 0:
            con.execute("CREATE TEMP TABLE reviewed AS SELECT * FROM part LIMIT 0")
        con.execute("INSERT INTO reviewed SELECT * FROM part SEMI JOIN wanted USING (plot_id)")
        con.execute("COPY part TO ? (FORMAT PARQUET, COMPRESSION ZSTD)", [str(folder / f"part_{i:03}.parquet")])


def _reviewed(con, root, inputs, features, n):
    annual = con.execute("SELECT * FROM reviewed ORDER BY plot_id, year").df()
    if len(annual) != n * 16:
        raise ValueError("Reviewed plots are missing from the V13 population")
    frozen = pd.read_parquet(root / FROZEN / "model_inputs.parquet",
                             filters=[("plot_id", "in", annual.plot_id.unique().tolist())])
    frozen = frozen.sort_values(["plot_id", "year"]).reset_index(drop=True)
    # Compare every reviewed predictor, then keep only imagery from this older assembled table.
    pd.testing.assert_frame_equal(annual, frozen[annual.columns], check_dtype=False, check_exact=True)
    if any(not np.isfinite(frozen[c].to_numpy()).all() for c in IMAGES):
        raise ValueError("Nonfinite image features")
    frame = pd.concat([annual, frozen[IMAGES]], axis=1)[["plot_id", *features]]
    frame.to_parquet(inputs / "reviewed.parquet", index=False, compression="zstd")


def _prepare(root: Path, dest: Path, stage: Path) -> dict:
    inputs = dest / "inputs"
    physical = inputs / "physical_assessor.duckdb"
    schema, parts, extra, provenance = _sources(root, physical)
    config = {"threads": 2, "memory_limit": "750MB", "temp_directory": str(stage / "spill")}
    with duckdb.connect(str(physical), read_only=True, config=config) as con:
        con.execute("CREATE TEMP TABLE roster AS SELECT plot_id, shard, in_paper FROM read_parquet(?)",
                    [str(inputs / "plots.parquet")])
        con.execute("CREATE TEMP TABLE wanted AS SELECT plot_id FROM read_parquet(?)",
                    [str(dest / "labels/splits.parquet")])
        n, unique = con.execute("SELECT count(*), count(DISTINCT plot_id) FROM wanted").fetchone()
        plots, ids, paper, valid = con.execute("""
            SELECT count(*), count(DISTINCT plot_id), sum(in_paper),
                   count(*) FILTER (in_paper IS NOT NULL AND shard BETWEEN 0 AND ?)
            FROM roster
        """, [SHARDS - 1]).fetchone()
        if not n or n != unique or not plots or plots != ids or plots != valid:
            raise ValueError("Invalid V13 roster or reviewed split IDs")
        _write_parts(con, stage, parts, extra, schema["categorical"])
        matched = con.execute("SELECT count(*) FROM matches WHERE year BETWEEN 2010 AND 2025").fetchone()[0]
        _reviewed(con, root, stage, schema["features"], n)
    sources = stage / "panel_sources.json"
    for path, content in [(sources, provenance), (stage / "input_schema.json", schema)]:
        path.write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")
    return dict(plots=plots, plot_years=plots * 16, paper_plots=paper, additional_plots=plots - paper,
                matched_assessor_years=matched, reviewed_plots=n, reviewed_years=n * 16,
                reviewed_predictor_disagreements=0, panel_sources_sha256=_sha(sources))


def build_panel(root: Path, dest: Path) -> dict:
    inputs = dest / "inputs"
    products = ("tabular", "reviewed.parquet", "input_schema.json", "panel_sources.json")
    for name in products:
        if (inputs / name).exists():
            raise FileExistsError(inputs / name)
    with TemporaryDirectory(prefix=".panel-", dir=inputs) as temp:
        stage = Path(temp)
        result = _prepare(root, dest, stage)
        for name in products:
            (stage / name).rename(inputs / name)
    return result
