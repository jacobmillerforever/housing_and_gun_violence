"""A published sparse annotation must never move a parcel or fill unreviewed years."""
import json

import pandas as pd
import pytest

from model import reviewer_labels as labels


def test_materialize_private_release(tmp_path):
    base = tmp_path / "model/release"
    base.mkdir(parents=True)
    original = pd.read_parquet(labels.ROOT / "model/release/split_manifest.parquet")
    old = original.groupby("tabular_split").head(1).copy()
    old.to_parquet(base / "split_manifest.parquet", index=False)
    legacy = pd.read_parquet(labels.ROOT / "model/release/labels.parquet", filters=[("plot_id", "in", old.plot_id.tolist())])
    legacy.to_parquet(base / "labels.parquet", index=False)
    old.iloc[:0].to_parquet(base / "withheld_legacy.parquet", index=False)
    labels.write_json(base / "SPLITS_LOCKED.json", {"yard_block_group": "yard", "files": {
        file.stem: labels.sha(file) for file in base.glob("*.parquet")}})
    switchers = tmp_path / "sites/chicago-land/dist/assets/switchers.json"
    switchers.parent.mkdir(parents=True)
    switchers.write_text('{"plots":[]}', encoding="utf-8")
    histories = tmp_path / "paper/replication/data/plot_histories.csv"
    histories.parent.mkdir(parents=True)
    histories.write_text("plot_id,2010\n", encoding="utf-8")
    index = old.copy()
    index["hold_reason"] = ""
    index["model_history"] = "V" * 16
    fresh = index.copy()
    fresh["plot_id"] = "new_" + fresh.tabular_split
    held = fresh.iloc[[0]].copy()
    held["plot_id"] = "held"
    held["hold_reason"] = "Withheld by frozen V12 design"
    held["tabular_split"] = None
    index_dir = tmp_path / labels.INDEX
    index_dir.mkdir(parents=True)
    pd.concat([index, fresh, held]).to_parquet(index_dir / "index.parquet", index=False)
    labels.write_json(index_dir / "receipt.json", {
        "index_sha256": labels.sha(index_dir / "index.parquet"),
        "switchers_sha256": labels.sha(switchers), "histories_sha256":labels.sha(histories),
        "split_sha256": labels.sha(base / "SPLITS_LOCKED.json")})

    correction = legacy.iloc[0]
    rows = [
        (pid, year, state, "V", "Example only", 1, "2026-12-01T00:00:00Z") for pid, year, state in
        [("new_train", 2019, "V"), ("new_train", 2020, "C"), ("new_validation", 2021, "R"),
         ("new_test", 2020, "O"), ("held", 2020, "Y"),
         (correction.plot_id, correction.year, "B" if correction.site_state != "B" else "R")]
    ]
    snapshot = tmp_path / "test-snapshot.csv"
    reviews = pd.DataFrame(rows, columns=["plot_id", "year", "state", "model_state", "note", "version", "published_at"])
    reviews.to_csv(snapshot, index=False)
    output = tmp_path / "version-one"
    receipt = labels.materialize(snapshot, output, workspace=tmp_path)
    assert labels.materialize(snapshot, output, workspace=tmp_path) == receipt
    merged = pd.read_parquet(output / "labels.parquet")
    assert len(merged) == len(legacy) + 4
    assert not merged.duplicated(labels.KEY).any()
    assert merged.loc[merged.plot_id.eq("new_train"), "year"].tolist() == [2019, 2020]
    assert merged.loc[merged.plot_id.eq("new_validation"), "tabular_split"].tolist() == ["validation"]
    assert merged.loc[merged.plot_id.eq("new_test"), "tabular_split"].tolist() == ["test"]
    assert merged.set_index(labels.KEY).at[(correction.plot_id, correction.year), "site_state"] == rows[-1][2]
    assert pd.read_parquet(output / "held_reviews.parquet").plot_id.tolist() == ["held"]
    assert "held" not in set(merged.plot_id)
    assert receipt["held_reviews"] == 1
    assert json.loads((output / "SPLITS_LOCKED.json").read_bytes()) == receipt
    assert labels.verify_base(tmp_path) == base
    reviews.loc[0, "model_state"] = "R"
    reviews.to_csv(snapshot, index=False)
    with pytest.raises(ValueError, match="different inputs"):
        labels.materialize(snapshot, output, workspace=tmp_path)
    with pytest.raises(ValueError, match="does not match"):
        labels.materialize(snapshot, tmp_path / "rejected", workspace=tmp_path)
    assert not (tmp_path / "rejected").exists()
