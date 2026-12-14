"""The paper's fixed cohort must survive broader score releases and later end years."""
import json
from pathlib import Path
import sys

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from paper import prepare_ownership, reproduce, update


@pytest.fixture
def packet(tmp_path, monkeypatch):
    paper = tmp_path / "paper"
    packet = paper / "replication"
    (packet / "data").mkdir(parents=True)
    geo = packet / "data/plot_geography.csv"
    geo.write_text("plot_id,block_group\nA,1\nB,\n", encoding="utf-8")
    release = {"files": {"data/plot_geography.csv": reproduce.digest(geo)},
               "first_year": 2010, "last_year": 2012}
    (paper / "release.json").write_text(json.dumps(release), encoding="utf-8")
    monkeypatch.setattr(reproduce, "PAPER", paper)
    for module in (reproduce, update, prepare_ownership):
        monkeypatch.setattr(module, "PACKET", packet)
    return packet


def decoded(root, ids):
    folder = root / "model"
    folder.mkdir()
    source = folder / "parcel_histories_2010_2026.parquet"
    pd.DataFrame(dict(plot_id=ids, replacement_history=["V" * 17] * len(ids))).to_parquet(source)
    receipt = dict(first_year=2010, last_year=2026, years=17, plots=len(ids),
                   model_sha256="example", histories_sha256=reproduce.digest(source))
    (folder / "SCORES_VERIFIED.json").write_text(json.dumps(receipt), encoding="utf-8")
    return folder


def test_conversion_keeps_complete_2010_roster_through_future_year(packet, tmp_path):
    output = tmp_path / "histories.csv"
    report = update.convert_histories(decoded(tmp_path, ["B", "C", "A"]), output)
    assert (report["source_plots"], report["filtered_out_plots"], report["plots"]) == (3, 1, 2)
    records = pd.read_csv(output)
    assert list(records.plot_id) == ["A", "B"]
    assert list(records.columns) == ["plot_id", *map(str, range(2010, 2027))]


def test_conversion_rejects_missing_id_even_with_extra_plots(packet, tmp_path):
    output = tmp_path / "histories.csv"
    with pytest.raises(ValueError, match="Missing 1 plots"):
        update.convert_histories(decoded(tmp_path, ["A", "C", "D"]), output)
    assert not output.exists()


def test_modified_published_geography_cannot_define_the_roster(packet):
    (packet / "data/plot_geography.csv").write_text("plot_id,block_group\nC,1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="differs"):
        reproduce.paper_roster()


@pytest.mark.parametrize("ids", [("A", "B", "C"), ("A", "C")])
def test_mixed_rosters_rejected_before_estimation_or_notebook_execution(packet, tmp_path, ids):
    data = tmp_path / "alternative"
    data.mkdir()
    (data / "block_groups.csv").write_text("group\n1\n", encoding="utf-8")
    (data / "plot_geography.csv").write_text("plot_id,block_group\n" + "".join(f"{i},1\n" for i in ids))
    (data / "plot_histories.csv").write_text("plot_id,2010,2011,2012\n" + "".join(f"{i},V,V,V\n" for i in ids))
    release = json.loads((packet.parent / "release.json").read_bytes())
    with pytest.raises(ValueError, match="CMAP 2010"):
        update.estimate(data, 2012)
    with pytest.raises(ValueError, match="CMAP 2010"):
        reproduce.replay(tmp_path / "new.ipynb", release, data)


def test_ownership_export_cannot_target_replication(packet, tmp_path):
    with pytest.raises(ValueError, match="frozen replication"):
        prepare_ownership.export(tmp_path, packet / "data")
