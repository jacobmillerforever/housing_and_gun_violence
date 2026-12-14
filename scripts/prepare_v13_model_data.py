"""Historical comparison only. This stages earlier predictors and the paired V12 baseline.

The inherited labels are incomplete. Use model/v13.py for the current data.
"""
import argparse
import json
from pathlib import Path
import tempfile

import duckdb
import numpy as np
import pandas as pd

from prepare_v13_switcher_review import DATA, KEY, NEXT, PHYSICAL, PREVIOUS, ROOT, lock_splits, read, sha
from rvr_model_frame import metadata
from rvr_model_inputs import embed, fetch, CLOSE, HIDDEN


LEGACY = DATA / "site_state_reversal_v10/model_inputs.parquet"
CACHE = NEXT / "feature_cache"
FEATURES = NEXT / "inputs"
BASELINE = ROOT / "output/site-state-v12"
TENSORS = DATA / "site_state_v7_full_panel_v1/full_inputs.json"
ADDED = ["physical_assessor_matched", "physical_residential_class_area_share", "physical_vacant_class_area_share",
         "physical_unambiguous_class_family_area_share", "physical_any_positive_building_value",
         "physical_largest_card_sqft", "physical_newest_year_built"]


def fresh_sites(roster):
    existing = pd.read_parquet(LEGACY, columns=["plot_id"]).plot_id.unique()
    # V12 refreshed the conversion and class-390 cohorts even when a legacy feature row existed.
    mask = roster.in_conversion_review | roster.in_class390_review | ~roster.plot_id.isin(existing)
    return roster.loc[mask, ["plot_id"]]


def fetch_image_data(fresh):
    # The reviewer's authenticated range reader uses the existing project login and a reusable HTTPS session.
    from download_switcher_review_images import LocalCloud, ReusableSession
    cloud = LocalCloud(read(TENSORS)["hidden_bucket"])
    if hasattr(cloud.session, "store"):
        cloud.session = ReusableSession(cloud.session)
    fetch(wanted=fresh,destination=CACHE,cloud=cloud,byte_limit=2**30,request_limit=15000)


def require_grid(frame, ids):
    keys = pd.MultiIndex.from_frame(frame[KEY])
    expected = pd.MultiIndex.from_product([ids,range(2010,2026)],names=KEY)
    if not keys.is_unique or len(keys)!=len(expected) or not expected.isin(keys).all():
        raise ValueError("Incomplete or duplicated plot-year grid")


def predictors(roster, fresh, names, categorical):
    old_ids = roster.loc[~roster.plot_id.isin(fresh.plot_id),"plot_id"]
    old = pd.read_parquet(LEGACY,columns=["plot_id",*names],filters=[("plot_id","in",old_ids.tolist())])
    emb = pd.read_parquet(CACHE/"queue_embeddings.parquet")
    require_grid(emb, fresh.plot_id)
    tab_names = [c for c in names if c not in set(CLOSE+HIDDEN+["close_image_available"])]
    with duckdb.connect(config={"threads":2,"memory_limit":"700MB"}) as con:
        con.register("selected",fresh)
        tab_root = DATA/"homework_v10_full/tabular"
        con.read_parquet(str(tab_root/"shard=*/*.parquet"),hive_partitioning=False).create_view("tabular")
        columns = ", ".join('t."'+c+'"' for c in tab_names)
        tab = con.sql("SELECT t.plot_id,"+columns+" FROM tabular t SEMI JOIN selected USING(plot_id)").df()
    require_grid(tab, fresh.plot_id)
    for col in tab_names:
        if col in categorical:
            tab[col] = tab[col].astype("string").fillna("__MISSING__").astype(str)
        else:
            tab[col] = pd.to_numeric(tab[col],errors="raise").astype(np.float32)
    combined = pd.concat([old,emb.merge(tab,on=KEY,validate="one_to_one")[["plot_id",*names]]],ignore_index=True)
    require_grid(combined, roster.plot_id)
    if not np.isfinite(combined[CLOSE+HIDDEN].to_numpy()).all():
        raise ValueError("Nonfinite aerial or context embeddings")
    with duckdb.connect(str(PHYSICAL),read_only=True) as con:
        con.register("selected",roster[["plot_id"]])
        physical = con.sql("""
            SELECT plot_id,year,1 AS physical_assessor_matched,
                   residential_class_area_share AS physical_residential_class_area_share,
                   vacant_class_area_share AS physical_vacant_class_area_share,
                   unambiguous_class_family_area_share AS physical_unambiguous_class_family_area_share,
                   any_positive_building_value::FLOAT AS physical_any_positive_building_value,
                   largest_card_sqft AS physical_largest_card_sqft,newest_year_built AS physical_newest_year_built
            FROM site_year SEMI JOIN selected USING(plot_id) WHERE match_status='matched'
        """).df()
    combined = combined.merge(physical,on=KEY,how="left",validate="one_to_one")
    combined["physical_assessor_matched"] = combined.physical_assessor_matched.fillna(0).astype("int8")
    for col in ADDED[1:]:
        combined[col] = combined[col].astype("float32")
    assert combined.loc[combined.physical_assessor_matched.eq(0),ADDED[1:]].isna().all().all()
    assert combined.physical_assessor_matched.sum()==len(physical)
    return combined.sort_values(KEY).reset_index(drop=True)


def paired_baseline(roster, lock):
    if sha(BASELINE/"parcel_year_scores_2010_2025.parquet")!=lock["v12_release"]["parcel_year_file_sha256"]:
        raise ValueError("Published V12 panel changed")
    held_path = BASELINE/"test_predictions.parquet"
    if sha(held_path)!=read(BASELINE/"RESULTS.json")["test_predictions_sha256"]:
        raise ValueError("Published V12 holdout changed")
    ids = roster.loc[roster.tabular_split.eq("test"),"plot_id"]
    cols = [*KEY,"predicted_state"]
    panel = pd.read_parquet(BASELINE/"parcel_year_scores_2010_2025.parquet", columns=cols,
                            filters=[("plot_id","in",ids.tolist())])
    held = pd.read_parquet(held_path,columns=cols,filters=[("plot_id","in",ids.tolist())])
    shared = panel.merge(held,on=KEY,validate="one_to_one",suffixes=("_panel","_holdout"))
    if not shared.predicted_state_panel.eq(shared.predicted_state_holdout).all():
        raise ValueError("V12 holdout and full-panel predictions disagree")
    result = pd.concat([panel.assign(source="published_panel"),held.loc[~held.plot_id.isin(panel.plot_id)].assign(source="published_holdout")])
    require_grid(result, ids)
    return result.sort_values(KEY)


def inherited_labels(roster):
    legacy=pd.read_parquet(PREVIOUS/"labels.parquet")
    if legacy.duplicated(KEY).any() or not legacy.plot_id.isin(roster.plot_id).all():
        raise ValueError("Historical labels do not align with the locked sites")
    # Every year of a re-reviewed site will come from the final human snapshot, including U and X.
    keep=~legacy.plot_id.isin(roster.loc[roster.in_switcher_set_aside,"plot_id"])
    sources=[c for c in legacy if c=="plot_id" or c not in roster]
    return legacy.loc[keep,sources].merge(roster,on="plot_id",validate="many_to_one").sort_values(KEY)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["fetch-images","assemble","verify"])
    action=parser.parse_args().action
    lock=lock_splits()
    roster=pd.read_parquet(NEXT/"design/split_manifest.parquet")
    if action=="verify" or FEATURES.exists():
        receipt=read(FEATURES/"READY.json")
        if (receipt["split_sha256"]!=lock["split_sha256"] or receipt["assessor_sha256"]!=sha(PHYSICAL)
                or receipt["historical_labels_sha256"]!=sha(PREVIOUS/"labels.parquet")):
            raise ValueError("Input sources differ from the frozen design")
        for name,hash_value in receipt["files"].items():
            if sha(FEATURES/name)!=hash_value:
                raise ValueError(f"Staged file changed: {name}")
        print(json.dumps({k:v for k,v in receipt.items() if k not in ("features","categorical")},indent=2))
        return
    fresh=fresh_sites(roster)
    if action=="fetch-images":
        fetch_image_data(fresh)
        return
    if sha(PHYSICAL)!=lock["physical_site_assessor_sha256"] or sha(PREVIOUS/"labels.parquet")!=lock["legacy_labels_sha256"]:
        raise ValueError("Assessor or historical label source changed")
    embed(destination=CACHE,expected_plots=len(fresh))
    names,categorical=metadata()
    frame=predictors(roster,fresh,names,categorical)
    baseline=paired_baseline(roster,lock)
    labels=inherited_labels(roster)
    with tempfile.TemporaryDirectory(dir=NEXT) as scratch:
        stage=Path(scratch)/"inputs"
        stage.mkdir()
        frame.to_parquet(stage/"model_inputs.parquet",compression="zstd",index=False)
        baseline.to_parquet(stage/"v12_test_baseline.parquet",index=False)
        labels.to_parquet(stage/"inherited_labels.parquet",index=False)
        manifest=dict(plots=len(roster),plot_years=len(frame),queue_plot_years=16*int(roster.in_switcher_set_aside.sum()),
                      fresh_image_histories=len(fresh),matched_assessor_years=int(frame.physical_assessor_matched.sum()),
                      heldout_baseline_plots=baseline.plot_id.nunique(),heldout_baseline_years=len(baseline),
                      historical_label_rows_staged=len(labels),pending_review_pass="switcher-annual-cards-v1",
                      split_sha256=lock["split_sha256"],assessor_sha256=lock["physical_site_assessor_sha256"],
                      historical_labels_path=(PREVIOUS/"labels.parquet").relative_to(ROOT).as_posix(),
                      historical_labels_sha256=lock["legacy_labels_sha256"],tensor_manifest_sha256=sha(TENSORS),
                      legacy_inputs_sha256=sha(LEGACY),encoder_sha256=read(TENSORS)["encoder"]["sha256"],
                      features=[*names,*ADDED],categorical=categorical,
                      files={p.name:sha(p) for p in stage.glob("*.parquet")})
        (stage/"READY.json").write_text(json.dumps(manifest,indent=2)+"\n",encoding="utf-8")
        stage.rename(FEATURES)
    print("Prepared",len(frame),"site-years and",len(baseline),"paired V12 test predictions",flush=True)


if __name__=="__main__":
    main()
