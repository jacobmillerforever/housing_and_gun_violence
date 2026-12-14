import hashlib
import json
from pathlib import Path
import sys

import duckdb
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import v13_panel as panel
import v13_population as pop


@pytest.fixture(autouse=True)
def short_test_paths(monkeypatch):
    # Windows sandbox temp directories consume much of the legacy MAX_PATH budget.
    monkeypatch.setattr(pop, "BASE", Path("b"))
    monkeypatch.setattr(pop, "COHORT", Path("paper.parquet"))


def _fixture(root, paper_id):
    for source in pop.population_sources(root):
        source.parent.mkdir(parents=True, exist_ok=True)
    cohort = root / pop.COHORT
    pd.DataFrame({"plot_id": [paper_id]}).to_parquet(cohort)
    digest = hashlib.sha256(cohort.read_bytes()).hexdigest()
    (root / pop.TABLES).write_text(json.dumps({"cohort.parquet": digest}))
    ids = ["paper", "late", "mixed", "nonres", "held", "unknown", "clash", "multi"]
    plots = pd.DataFrame({"plot_id": ids, "member_pins": [[p] for p in ids[:-1]] + [["x", "y"]],
                          "member_count": [1] * 7 + [2]})
    plots.to_parquet(root / pop.BASE / "plots.parquet")
    for y in pop.VINTAGES:
        annual, single, combined = pop._inventory(root, y)
        plots.assign(year=y, pin10=ids, training_geometry_hold=plots.plot_id.eq("held"),
                     dated_geometry_available=~(plots.plot_id.eq("late") & (y == 2010))).to_parquet(annual)
        rows = [("paper", "1151" if y == 2010 else "4140", 1.), ("late", "4110", 1.),
                ("mixed", "1216", 1.), ("nonres", "4140", 1.), ("held", "1111", 1.),
                ("unknown", "1112", .98), ("unknown", "9999", .02),
                ("clash", "1111", .6), ("clash", "4110", .402), ("multi", "1111", 1.)]
        pd.DataFrame(rows, columns=["pin10", "code", "share"]).assign(year=y).to_parquet(single)
        pd.DataFrame({"plot_id": ["multi"] * 3, "code": ["1130", "4110", "1216"],
                      "share": [.25, .25, .5] if y == 2023 else [.1, .1, .8]}).to_parquet(combined)


def test_any_observed_inventory_and_frozen_paper(tmp_path):
    _fixture(tmp_path, "paper")
    release = tmp_path / "release"
    result = pop.build_population(tmp_path, release)
    assert (result["plots"], result["paper_plots"], result["plot_years"]) == (3, 1, 48)
    roster = pd.read_parquet(release / "inputs/plots.parquet").set_index("plot_id")
    assert set(roster.index) == {"paper", "late", "multi"}
    assert roster.index[roster.in_paper].tolist() == ["paper"]
    assert roster.at["multi", "cmap_2023"] and not roster.at["multi", "cmap_2020"]
    assert roster.at["late", "shard"] == int(hashlib.md5(b"late").hexdigest()[:8], 16) % 128
    obs = pd.read_parquet(release / "inputs/cmap.parquet").set_index(["plot_id", "year"])
    assert len(obs) == 15 and obs.index.is_unique
    assert pd.isna(obs.at[("late", 2010), "vacant_share"])
    assert obs.at[("late", 2013), "vacant_share"] == 1
    assert obs.at[("paper", 2013), "vacant_share"] == 0
    assert obs.at[("multi", 2023), "major_code"] == "1216"
    with pytest.raises(FileExistsError):
        pop.build_population(tmp_path, release)


def test_same_sized_but_wrong_paper_ids_fail(tmp_path):
    _fixture(tmp_path, "late")
    with pytest.raises(ValueError, match="membership"):
        pop.build_population(tmp_path, tmp_path / "release")
    assert not (tmp_path / "release/inputs/plots.parquet").exists()


def test_panel_grid_and_replay_precedence(tmp_path):
    with duckdb.connect() as con:
        con.execute("CREATE TABLE roster AS SELECT * FROM (VALUES ('a',true,0), ('b',false,0)) p(plot_id,in_paper,shard)")
        con.execute("CREATE TABLE wanted AS SELECT 'b' AS plot_id")
        con.execute("CREATE TABLE site_year AS SELECT 'b' AS plot_id, 2015 AS year, 'matched' AS match_status, "
                    + ", ".join("1.0 AS " + c for c in panel.ASSESSOR))
        frame = pd.DataFrame({"plot_id": "a", "year": range(2010, 2026), "category": "released"})
        main, extra = str(tmp_path / "main.parquet"), str(tmp_path / "extra.parquet")
        frame.to_parquet(main)
        pd.concat([frame.assign(category="replay"), frame.assign(plot_id="b", category="new")],
                  ignore_index=True).to_parquet(extra)
        panel._write_parts(con, tmp_path, [[main]], [extra], ["category"])
        reviewed = con.sql("FROM reviewed").df()
        assert len(reviewed) == 16 and reviewed.plot_id.eq("b").all()
        assert reviewed.physical_assessor_matched.sum() == 1
        assert reviewed.physical_largest_card_sqft.notna().sum() == 1
        assert con.sql("SELECT DISTINCT category FROM part WHERE plot_id = 'a'").fetchall() == [("released",)]
        con.execute("UPDATE part SET year = 2024 WHERE year = 2025 AND plot_id = 'b'")
        with pytest.raises(ValueError, match="duplicated"):
            panel._check_grid(con, 0)
