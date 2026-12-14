import json
from pathlib import Path
import sqlite3
import sys

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import v13_labels as v


def decision(pid, year, state, source=v.TREATED, date="2026-11-01"):
    return dict(plot_id=pid, year=year, site_state=state, source=source, reviewed_at_utc=date,
                population_excluded=False, image_sha256_label=f"{pid}_{year}", atlas_hold="")


def test_current_human_reconciliation():
    roster = pd.DataFrame(dict(plot_id=["a", "b", "c", "d"],
                               in_switcher_set_aside=[False, True, False, False],
                               tabular_split=["train", "test", "validation", "quarantine"]))
    records = pd.DataFrame([
        decision("a", 2010, "R"), decision("a", 2010, "C", "atlas", "2026-12-12"),
        decision("a", 2011, "V"), decision("a", 2011, None, "atlas", "2026-12-12"),
        decision("b", 2010, "R"), decision("b", 2010, "U", v.CARDS, "2026-12-13"),
        decision("b", 2011, "C"), decision("b", 2012, "R", v.CARDS), decision("b", 2013, "X", v.CARDS),
        decision("c", 2010, "Y"), decision("d", 2010, "R"),
        decision("e", 2010, "V"), decision("ineligible", 2010, "O"),
    ])
    result, previous = v._reconcile(records, roster, set("abcde"))
    assert len(previous) == 3
    assert len(result) == 8 and result.plot_id.isin(set("abcde")).all()
    assert result[result.supervised].site_state.tolist() == ["C", "R", "Y"]
    assert result[result.supervised].tabular_split.tolist() == ["train", "test", "validation"]
    assert result[result.site_state.isin(["U", "X"])].supervised.sum() == 0
    assert result.set_index(v.KEY).at[("b", 2011), "hold_reason"] == "pending_annual_card"
    assert result.set_index(v.KEY).at[("d", 2010), "hold_reason"] == "split_conflict"
    assert result.set_index(v.KEY).at[("e", 2010), "hold_reason"] == "outside_locked_design"


def test_rejects_ambiguous_decisions_and_shared_images():
    roster = pd.DataFrame(dict(plot_id=["a", "b"], in_switcher_set_aside=[False, False],
                               tabular_split=["train", "test"]))
    a, b = decision("a", 2020, "C"), decision("b", 2020, "R")
    with pytest.raises(ValueError, match="ambiguous"):
        v._reconcile(pd.DataFrame([a, a]), roster, set("ab"))
    b["image_sha256_label"] = a["image_sha256_label"]
    with pytest.raises(ValueError, match="shared supervised image"):
        v._reconcile(pd.DataFrame([a, b]), roster, set("ab"))


def test_rubric_and_displayed_image_validation():
    a = dict(annotation_purpose="site_state", annotation_target="displayed_image",
             rubric_version=v.RUBRIC, rubric_sha256=v.RUBRIC_SHA, reviewer="Jacob",
             reviewer_kind="human", pass_id=v.PASSES[v.CARDS], site_state="V",
             image_sha256="a"*64, image_id="a_2025", reviewed_at_utc="2026-12-13", member_pins=["1"])

    def read(**kwargs):
        return v._human(v.CARDS, ("a", 2025, 1, json.dumps({**a, **kwargs})),
                        {v.CARDS: {("a", 2025)}}, {("a", 2025): "a"*64})

    assert read()["label_view"] == "wide"
    assert read(reviewer="system_conversion") is None
    for change in (dict(image_sha256="b"*64), dict(rubric_version="old"), dict(rubric_sha256="b"*64),
                   dict(site_state="Z"), dict(reviewer_kind="assistant")):
        with pytest.raises(ValueError):
            read(**change)


def test_exact_displayed_view_on_held_and_active_rows(tmp_path):
    (tmp_path / "labels").mkdir()
    (tmp_path / "images").mkdir()
    labels = pd.DataFrame([decision("a", 2021, "C"), decision("b", 2021, "U", v.CARDS)])
    labels["label_view"] = ["close", "wide"]
    labels.to_parquet(tmp_path / "labels/labels.parquet")
    images = pd.DataFrame(dict(plot_id=["a", "b"], year=[2021, 2021],
                               close_image_sha256=["a_2021", "other"],
                               wide_image_sha256=["other", "b_2021"]))
    path = tmp_path / "images/committed_2021.parquet"
    images.to_parquet(path)
    assert v.verify_label_images(tmp_path)["by_view"] == {"close": 1, "wide": 1}
    images.loc[1, ["close_image_sha256", "wide_image_sha256"]] = ["b_2021", "other"]
    images.to_parquet(path)
    with pytest.raises(ValueError, match="2021"):
        v.verify_label_images(tmp_path)


def test_draft_and_published_revision_remain_separate(tmp_path, monkeypatch):
    db_path = tmp_path / "review.sqlite3"
    monkeypatch.setattr(v, "_stores", lambda root: {"atlas": db_path})
    index = tmp_path / v.ATLAS / "switcher-splits-v1"
    index.mkdir(parents=True)
    pd.DataFrame([dict(plot_id="a", model_history="V"*16, hold_reason="")]).to_parquet(index / "index.parquet")
    (index / "receipt.json").write_text(json.dumps({"index_sha256": v._sha(index / "index.parquet")}))
    db = sqlite3.connect(db_path)
    try:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE revisions(plot_id,year,version,state,model_state,note,updated_at);
            CREATE TABLE published(plot_id,year,version,published_at);
            INSERT INTO revisions VALUES ('a',2022,1,'R','V','','2026-12-11');
            INSERT INTO published VALUES ('a',2022,1,'2026-12-11');
        """)
        initial = v.live_label_digest(tmp_path)
        db.execute("INSERT INTO revisions VALUES ('a',2022,2,'C','V','','2026-12-12')")
        db.commit()
        assert v.live_label_digest(tmp_path) != initial
        published, drafts = v._atlas([r for _, r in v._records(tmp_path)], tmp_path)
        assert published.site_state.tolist() == ["R"]
        assert drafts.site_state.tolist() == ["C"]
    finally:
        db.close()
