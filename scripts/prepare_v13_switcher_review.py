"""Historical comparison only. This locks the earlier evaluation groups and freezes review results.

Use model/v13.py for current data and scripts/review_switcher_site_states.py for annual review.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile

import duckdb
from networkx.utils import UnionFind
import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data/interim/research"
PREVIOUS = DATA / "site_state_v12"
NEXT = DATA / "site_state_v13"
DESK = DATA / "switcher_set_aside_desk_20261213"
PASS = ROOT / "data/annotations/switcher_set_aside_annual_cards_v1"
PHYSICAL = DATA / "physical_site_assessor_v1/site_assessor.duckdb"
KEY = ["plot_id", "year"]


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def readiness():
    roster = read(PASS / "roster.json")
    manifest = read(PASS / "pass.json")
    if sha(PASS / "roster.json") != manifest["artifacts"]["roster.json"] or manifest["pass_id"] != "switcher-annual-cards-v1":
        raise ValueError("Unexpected switcher labeling pass")
    wanted = {(row["plot_id"], year) for row in roster for year in row["available_years"]}
    if (len(roster), len(wanted)) != (manifest["plots"], manifest["available_images"]):
        raise ValueError("Label roster disagrees with its manifest")
    with sqlite3.connect((PASS / "decisions.sqlite3").as_uri() + "?mode=ro", uri=True) as con:
        saved = {(p,y):(json.loads(a),r) for p,y,a,r in con.execute(
            "SELECT plot_id,year,annotation,revision FROM decisions WHERE json_extract(annotation,'$.site_state') IS NOT NULL")}
    if not saved.keys() <= wanted:
        raise ValueError("Unexpected saved image in switcher review")
    return dict(complete=saved.keys()==wanted, reviewed_images=len(saved), expected_images=len(wanted),
                reviewed_plots=sum(all((p["plot_id"],y) in saved for y in p["available_years"]) for p in roster),
                expected_plots=len(roster)), saved


def split_table():
    previous = pd.read_parquet(PREVIOUS/"split_manifest.parquet").set_index("plot_id", verify_integrity=True)
    withheld = pd.read_parquet(PREVIOUS/"withheld_legacy.parquet").set_index("plot_id", verify_integrity=True)
    queue = pd.DataFrame(read(DESK/"queue.json")).set_index("plot_id", verify_integrity=True)
    ids = previous.index.union(queue.index)
    broad_dir = DATA/"cmap_training_sample_v1"
    broad = pd.read_parquet(broad_dir/"split_manifest.parquet", filters=[("plot_id","in",ids.tolist())]).set_index("plot_id")
    grid = pd.read_parquet(broad_dir/"annual/plots_2020.parquet", columns=["plot_id","proposed_spatial_block"],
                           filters=[("plot_id","in",queue.index.tolist())]).set_index("plot_id").proposed_spatial_block
    out = previous.reindex(ids).copy()
    out["in_switcher_set_aside"] = ids.isin(queue.index)
    out["v12_role"] = out.tabular_split
    out["original_spatial_block"] = out.original_spatial_block.fillna(grid)
    out["block_group_geoid"] = out.block_group_geoid.fillna(queue.block_group)
    out["prior_image_model_train_exposure"] = out.prior_image_model_train_exposure.fillna(broad.prior_image_model_train_exposure)
    out["evaluation_component_id"] = out.evaluation_component_id.fillna(broad.evaluation_component_id)
    out["cohort"] = out.cohort.fillna("switcher_set_aside")
    for flag in ["in_conversion_review","in_class390_review"]:
        out[flag] = out[flag].eq(True)
    if out.original_spatial_block.isna().any() or not queue.index.isin(broad.index).all():
        raise ValueError("Missing spatial assignment")
    groups = UnionFind(ids)

    def link(grouped):
        for _, members in grouped:
            plots = members.index.unique().tolist()
            if len(plots)>1:
                groups.union(*plots)

    for field in ["original_spatial_block","split_group","block_group_geoid","evaluation_component_id"]:
        link(out.groupby(field))
    # V12's broad component lookup also covers legacy rows with no stored component ID.
    link(broad.groupby("evaluation_component_id"))
    hashes = []
    for path in [DATA/"site_state_temporal_v8/image_identity_audit.parquet", ROOT/"output/rvr-audit-100/image_sources.parquet"]:
        audit = pd.read_parquet(path, columns=["plot_id","close_image_sha256","wide_image_sha256"])
        for col in ["close_image_sha256","wide_image_sha256"]:
            hashes.append(audit[["plot_id",col]].rename(columns={col:"sha256"}))
    for directory in [DATA/"v11_conversion_cluster_review",DATA/"assessor_class390_review50",DESK]:
        audit = pd.read_parquet(directory/"images.parquet",columns=["plot_id","view","sha256"])
        hashes.append(audit.loc[audit.view.isin(["close","wide"]), ["plot_id","sha256"]])
    images = pd.concat(hashes).dropna().drop_duplicates()
    images = images[images.plot_id.isin(ids)]
    link(images[images.sha256.duplicated(keep=False)].set_index("plot_id").groupby("sha256"))
    with duckdb.connect(str(PHYSICAL),read_only=True) as con:
        later = con.sql("""SELECT DISTINCT p.plot_id,p.pin10 FROM site_pin_year p JOIN site_year s USING(plot_id,year)
                           WHERE s.match_status='matched'""").df()
    original = pd.read_parquet(broad_dir/"parcel_plot_crosswalk.parquet",columns=["plot_id","pin10"])
    parcels = pd.concat([later,original[original.pin10.isin(later.pin10) | original.plot_id.isin(ids)]])
    parcels = parcels.drop_duplicates()
    link(parcels[parcels.pin10.duplicated(keep=False)].set_index("plot_id").groupby("pin10"))
    out["split_group"] = [groups[p] for p in ids]
    # Stable names for the parts that contain supervised examples.
    out["split_group"] = out.groupby("split_group").apply(lambda g: g.index.min()).reindex(out.split_group).to_numpy()
    anchors = previous.tabular_split.combine_first(withheld.final_role).reindex(ids)
    preferred = broad.assigned_split.replace("val","validation").reindex(ids)
    for _, group in out.groupby("split_group"):
        protected = set(anchors.loc[group.index].dropna())
        if len(protected)>1:
            role = "quarantine"
        elif protected:
            role = protected.pop()
        else:
            votes = preferred.loc[group.index].value_counts()
            role = sorted(votes.index, key=lambda v:(-votes[v],v))[0]
        if role not in {"train","validation","test","quarantine"}:
            raise ValueError(f"Unknown split role {role}")
        out.loc[group.index,"tabular_split"] = role
    assert out.groupby("split_group").tabular_split.nunique().max()==1
    return out.reset_index(names="plot_id")


def lock_splits():
    folder = NEXT/"design"
    if folder.is_dir():
        lock = read(folder/"comparison.json")
        if sha(folder/"split_manifest.parquet") != lock["split_sha256"]:
            raise ValueError("Locked evaluation groups changed")
        return lock
    prior = read(PREVIOUS/"SPLITS_LOCKED.json")
    for artifact in ("split_manifest","withheld_legacy","labels"):
        if sha(PREVIOUS/(artifact+".parquet")) != prior["files"][artifact]:
            raise ValueError("V12 training release changed")
    table = split_table()
    NEXT.mkdir(exist_ok=True,parents=True)
    with tempfile.TemporaryDirectory(dir=NEXT) as tmp:
        stage = Path(tmp)/"design"
        stage.mkdir()
        table.to_parquet(stage/"split_manifest.parquet",index=False)
        q = table[table.in_switcher_set_aside]
        lock = dict(version="V13",split_sha256=sha(stage/"split_manifest.parquet"),
                    physical_site_assessor_sha256=sha(PHYSICAL),v12_release=read(ROOT/"output/site-state-v12/SCORES_VERIFIED.json"),
                    queue_sha256=sha(DESK/"queue.json"),pass_sha256=sha(PASS/"pass.json"),
                    legacy_labels_sha256=prior["files"]["labels"],review_roles=q.tabular_split.value_counts().to_dict(),
                    primary="First confirmed vacant-to-housing construction onset on fully classifiable held-out histories: "
                            "first C of V C* R, or R for a direct switch. Report exact-year hits / human switchers, early, late, missed, "
                            "and false switches on human non-switchers, all on the identical sites for V12 and V13.",
                    secondary="First housing arrival in the confirmed episode, within-one-year timing, annual state accuracy; "
                              "separate results for new set-asides, legacy holdouts, matched assessor histories, and encoder-unexposed sites. "
                              "Report paired uncertainty clustered by split group and subset counts. Set-asides were selected while reviewing V12.",
                    excluded_labels="U and X complete the review but are not physical-state training targets. "
                                    "Report incomplete/uncertain histories outside the exact-timing denominator.")
        (stage/"comparison.json").write_text(json.dumps(lock,indent=2),encoding="utf-8")
        stage.rename(folder)
    return lock


def freeze(saved, lock):
    folder = NEXT/"review_snapshot"
    if folder.exists():
        receipt = read(folder/"receipt.json")
        if sha(folder/"labels.parquet")!=receipt["labels_sha256"] or receipt["split_sha256"]!=lock["split_sha256"]:
            raise ValueError("Existing frozen training snapshot changed")
        return receipt
    manifest = read(PASS/"pass.json")
    expected = read(DESK/"READY.json")
    if (sha(DESK/"images.parquet")!=expected["images_sha256"] or sha(DESK/"queue.json")!=lock["queue_sha256"]
            or sha(PASS/"pass.json")!=lock["pass_sha256"] or sha(PHYSICAL)!=lock["physical_site_assessor_sha256"]):
        raise ValueError("Review or assessor inputs differ from the evaluation design")
    images = pd.read_parquet(DESK/"images.parquet",filters=[("view","=","wide")]).set_index(KEY,verify_integrity=True).sha256
    labels = []
    for (pid,year),(a,revision) in sorted(saved.items()):
        if (a["pass_id"]!=manifest["pass_id"] or a["reviewer_kind"]!="human" or a["site_state"] not in "RNBCAYOVUX"
                or a["image_sha256"]!=images.at[(pid,year)] or a["rubric_sha256"]!=manifest["artifacts"]["rubric.json"]):
            raise ValueError(f"Label provenance mismatch at {pid}/{year}")
        labels.append(dict(plot_id=pid,year=year,site_state=a["site_state"],revision=revision,reviewed_at_utc=a["reviewed_at_utc"],
                           label_view="wide",image_sha256_label=a["image_sha256"],evidence_sha256=a["evidence_sha256"],
                           model_assisted=a["model_assisted"],review_queue=lock["queue_sha256"],source="switcher_set_aside"))
    with tempfile.TemporaryDirectory(dir=NEXT) as tmp:
        stage = Path(tmp)/"snapshot"
        stage.mkdir()
        pd.DataFrame(labels).to_parquet(stage/"labels.parquet",index=False)
        receipt = dict(labels=len(labels),labels_sha256=sha(stage/"labels.parquet"),split_sha256=lock["split_sha256"])
        (stage/"receipt.json").write_text(json.dumps(receipt,indent=2),encoding="utf-8")
        stage.rename(folder)
    return receipt


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["status","lock-splits","freeze"])
    action=parser.parse_args().action
    if action=="lock-splits":
        print(json.dumps(lock_splits()["review_roles"]))
    else:
        status,saved=readiness()
        print(json.dumps(status),flush=True)
        if action=="freeze":
            if not status["complete"]:
                raise SystemExit(3)
            print(json.dumps(freeze(saved,lock_splits())))
