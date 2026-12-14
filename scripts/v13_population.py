"""Rebuild V13 eligibility from observed, dated CMAP overlaps on the broad plot registry."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb


VINTAGES = (2010, 2013, 2015, 2020, 2023)
CODES = ("1111", "1112", "1130", "1140", "1151", "4110")
RESEARCH = Path("data/interim/research")
BASE = RESEARCH / "cmap_training_sample_v1"
COHORT = RESEARCH / "homework_cmap2010_v1/cohort.parquet"
TABLES = Path("model/release/tables.json")


def _inventory(root: Path, year: int) -> tuple[Path, Path, Path]:
    base = root / BASE
    return (base / f"annual/plots_{year}.parquet", base / f"cmap/overlaps_{year}.parquet",
            base / f"targets/combined_overlaps_{year}.parquet")


def population_sources(root: Path) -> list[Path]:
    return [root / TABLES, root / COHORT, root / BASE / "plots.parquet",
            *(p for y in VINTAGES for p in _inventory(root, y))]


def _add_inventory(con, root: Path, year: int) -> None:
    plots, single, combined = map(str, _inventory(root, year))
    n, distinct, bad_years = con.execute("""
        SELECT count(*), count(DISTINCT a.plot_id), count(*) FILTER (
            a.year IS DISTINCT FROM ? OR p.plot_id IS NULL OR a.member_count IS DISTINCT FROM p.member_count)
        FROM read_parquet(?) a FULL JOIN registry p USING (plot_id)
    """, [year, plots]).fetchone()
    if not n or n != distinct or bad_years:
        raise ValueError(f"Invalid plot registry for CMAP {year}")
    if con.execute("SELECT count(*) FROM read_parquet(?) WHERE year IS DISTINCT FROM ?",
                   [single, year]).fetchone()[0]:
        raise ValueError(f"Wrong CMAP vintage in {single}")
    # Multi-PIN shares are calculated on the dissolved plot. Summing member shares double-counts area.
    con.execute("""
        INSERT INTO observations
        WITH p AS (
            SELECT plot_id, pin10, member_count, dated_geometry_available, training_geometry_hold
            FROM read_parquet(?)
        ), detail AS (
            SELECT p.plot_id, o.code, o.share FROM p JOIN read_parquet(?) o USING (pin10)
            WHERE p.member_count = 1 AND p.dated_geometry_available
            UNION ALL
            SELECT p.plot_id, o.code, o.share FROM p JOIN read_parquet(?) o USING (plot_id)
            WHERE p.member_count > 1 AND p.dated_geometry_available
        ), totals AS (
            SELECT plot_id, sum(IF(list_contains(?, code), share, 0)) AS housing_share,
                   sum(IF(code = '4110', share, 0)) AS vacant_share,
                   arg_max(code, share ORDER BY code) AS major_code,
                   sum(share) AS coverage_share, sum(IF(code = '9999', share, 0)) AS unknown_share
            FROM detail GROUP BY plot_id
        )
        SELECT p.plot_id, ?, t.* EXCLUDE (plot_id),
               coalesce(NOT p.training_geometry_hold AND coverage_share - unknown_share >= 0.99
                        AND coverage_share <= 1.001 AND housing_share + vacant_share >= 0.50, false)
        FROM p LEFT JOIN totals t USING (plot_id)
    """, [plots, single, combined, list(CODES[:-1]), year])


def _prepare(root: Path, stage: Path) -> dict:
    cohort = root / COHORT
    with cohort.open("rb") as src:
        digest = hashlib.file_digest(src, "sha256").hexdigest()
    if digest != json.loads((root / TABLES).read_text(encoding="utf-8"))["cohort.parquet"]:
        raise ValueError("Paper cohort differs from the released V12 cohort")

    config = {"threads": 2, "memory_limit": "650MB", "temp_directory": str(stage / "spill")}
    with duckdb.connect(config=config) as con:
        con.execute("CREATE TABLE registry AS SELECT plot_id, member_count, member_pins FROM read_parquet(?)",
                    [str(root / BASE / "plots.parquet")])
        con.execute("""CREATE TABLE observations (
            plot_id VARCHAR, year INTEGER, housing_share DOUBLE, vacant_share DOUBLE, major_code VARCHAR,
            coverage_share DOUBLE, unknown_share DOUBLE, eligible BOOLEAN)""")
        for year in VINTAGES:
            _add_inventory(con, root, year)
        con.execute("CREATE VIEW qualified AS SELECT plot_id, year FROM observations WHERE eligible")
        con.execute("CREATE TABLE paper AS SELECT plot_id FROM read_parquet(?)", [str(cohort)])
        mismatch = con.execute("""
            WITH observed AS (SELECT plot_id FROM qualified WHERE year = 2010)
            (SELECT * FROM observed EXCEPT ALL SELECT * FROM paper)
            UNION ALL (SELECT * FROM paper EXCEPT ALL SELECT * FROM observed)
            LIMIT 1
        """).fetchone()
        if mismatch:
            raise ValueError(f"CMAP 2010 membership disagrees with the paper at {mismatch[0]}")
        flags = ", ".join(f"bool_or(year = {y}) AS cmap_{y}" for y in VINTAGES)
        con.execute(f"""
            CREATE TABLE roster AS
            SELECT plot_id, (('0x' || left(md5(plot_id), 8))::UBIGINT % 128)::INTEGER AS shard,
                   {flags}, bool_or(year = 2010) AS in_paper, min(year) AS first_year
            FROM qualified GROUP BY plot_id
        """)
        counts = dict(con.execute("SELECT year, count(*) FROM qualified GROUP BY year").fetchall())
        first = dict(con.execute("SELECT first_year, count(*) FROM roster GROUP BY first_year").fetchall())
        if set(counts) != set(VINTAGES):
            raise ValueError("A CMAP inventory yielded no qualifying plots")
        con.execute("""
            COPY (SELECT r.* EXCLUDE (first_year), p.member_pins
                  FROM roster r JOIN registry p USING (plot_id) ORDER BY plot_id)
            TO ? (FORMAT PARQUET, COMPRESSION ZSTD)
        """, [str(stage / "plots.parquet")])
        con.execute("""
            COPY (SELECT * FROM observations SEMI JOIN roster USING (plot_id) ORDER BY plot_id, year)
            TO ? (FORMAT PARQUET, COMPRESSION ZSTD)
        """, [str(stage / "cmap.parquet")])
    total = sum(first.values())
    return dict(plots=total, plot_years=total * 16, paper_plots=counts[2010],
                additional_plots=total - counts[2010], codes=list(CODES), vintages=list(VINTAGES),
                unavailable_vintages=[2018], by_vintage={str(y): counts[y] for y in VINTAGES},
                first_qualifying_vintage={str(y): first.get(y, 0) for y in VINTAGES},
                policy="At least 50% combined residential or residential-vacant area in any observed "
                       "inventory on dated geometry without a geometry hold, at least 99% known "
                       "coverage and at most 100.1% total overlap. Paper membership uses 2010 alone.")


def build_population(root: Path, dest: Path) -> dict:
    """Apply the paper's classification rule independently to each available inventory."""
    inputs = dest / "inputs"
    inputs.mkdir(parents=True, exist_ok=True)
    products = ("plots.parquet", "cmap.parquet")
    for name in products:
        if (inputs / name).exists():
            raise FileExistsError(inputs / name)
    with TemporaryDirectory(prefix=".population-", dir=inputs) as temp:
        stage = Path(temp)
        result = _prepare(root, stage)
        for name in products:
            (stage / name).rename(inputs / name)
    return result
