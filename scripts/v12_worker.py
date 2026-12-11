"""Train and deploy V12 using independent spatial histories and the completed class-390 review."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import shutil

from catboost import CatBoostClassifier
import numpy as np
import pandas as pd
import torch
import pyarrow as pa
import pyarrow.parquet as pq

import v11_worker as base
from context_cloud_common import atomic_json, sha
from rvr_model_features import decode, features
from rvr_model_frame import metadata, CLASSES
from rvr_model_inputs import KEY, RESEARCH, ROOT
from rvr_model_metrics import encode

DATA = RESEARCH / "site_state_v12"
OUT = ROOT / "output/site-state-v12"
CACHE = DATA / "worker_cache"
YALE = "plot_d65cf454440e8f861818"
SPECS = {"rich_equal": ("rich", False), "rich_balanced": ("rich", True), "compact_balanced": ("compact", True)}
DECODERS = base.DECODERS
PROTOCOL = {
    "candidates": SPECS, "decoders": DECODERS, "iterations": 650, "depth": 6, "seed": 3821,
    "balanced_weights": "Inverse square root of class frequency, relative to largest class, capped at three. Within each class scale by inverse square root of number of training parcels in that spatial group and class, normalized to retain the class total.",
    "extra_features": "Assessor class 390 in given year, fraction over the entire retrospective history, and fraction over the adjacent five years.",
    "folds": "Three deterministic folds of complete spatial components containing class-390 training sites. Omit all plots from each held component for its PCA, boundary and classifier fits.",
    "loss": "0.50 full-validation annual error + 0.15 (1 - full-validation macro F1) + 0.10 (1 - full-validation active-open-land F1) + 0.20 class-390 spatial training-fold balanced annual error across O and other physical uses + 0.05 exact conversion-onset symmetric differences per complete validation history.",
    "test_used_for_selection": False,
}


def configure():
    # The shared immutable tensor reader resolves its cache relative to this release.
    base.CACHE = CACHE
    OUT.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)


def enhancement(frame, directory, fit=False):
    f, compact, edge = features(frame, fit=fit, directory=directory)
    indicator = f.assessor_class_mode.eq("390").to_numpy(dtype=np.float32).reshape(-1, 16)
    timeline = np.pad(indicator, ((0,0),(2,2)), mode="edge")
    local = np.lib.stride_tricks.sliding_window_view(timeline, 5, axis=1).mean(axis=-1)
    names = ["assessor_390_current", "assessor_390_history_share", "assessor_390_local_share"]
    extra = pd.DataFrame({names[0]: indicator.ravel(), names[1]: np.repeat(indicator.mean(axis=1), 16),
                          names[2]: local.ravel()}, index=f.index)
    return pd.concat([f, extra], axis=1), compact + names, edge


def fit_weights(train, truth):
    table = train[["plot_id", "split_group"]].assign(state=truth)
    counts = table.state.value_counts()
    class_weight = np.sqrt(counts.max() / counts).clip(upper=3.)
    plots = table.groupby(["state", "split_group"]).plot_id.transform("nunique")
    spatial = 1. / np.sqrt(plots)
    return (spatial / spatial.groupby(table.state).transform("mean") * table.state.map(class_weight)).to_numpy()


def open_indicators(truth, pred):
    o = CLASSES.index("O")
    known = truth >= 0
    y, p = known & (truth == o), known & (pred == o)
    return dict(actual=int(y.sum()), predicted=int(p.sum()), correct=int((y & p).sum()),
                precision=float((y & p).sum() / p.sum()) if p.any() else None,
                recall=float((y & p).sum() / y.sum()) if y.any() else None,
                f1=float(2 * (y & p).sum() / (y.sum() + p.sum())) if y.sum() + p.sum() else None)


def stratified_errors(truth, pred):
    known = truth >= 0
    o = CLASSES.index("O")
    return [int(((truth == o) & known).sum()), int(((truth == o) & (pred != truth) & known).sum()),
            int(((truth != o) & known).sum()), int(((truth != o) & (pred != truth) & known).sum())]


def all_metrics(frame, truth, pred):
    result = base.metrics(frame, truth, pred)
    # The historical diagnostics retain their original cohorts.
    roster = frame.iloc[::16]
    mask_class = roster.in_class390_review.to_numpy(dtype=bool)
    switchers = roster.cohort.eq("switcher_reviewer").to_numpy(dtype=bool)
    hist = ~mask_class & ~roster.in_conversion_review.to_numpy(dtype=bool) & ~switchers
    sets = {"all": np.ones(len(roster), dtype=bool), "historical":hist, "class390_review":mask_class,
            "prior_release": ~mask_class & ~switchers, "conversion_review":roster.in_conversion_review.to_numpy(dtype=bool),
            "switcher_reviewer":switchers}
    for name, mask in sets.items():
        if not mask.any():
            result.pop(name, None)
            continue
        if name not in result or name == "historical":
            annual = np.repeat(mask,16)
            result[name] = base.metrics(frame.iloc[np.flatnonzero(annual)], truth[mask], pred[mask])["all"]
        result[name]["active_open_land"] = open_indicators(truth[mask],pred[mask])
    return result


def experiment(train, valid, truth_train, truth_valid, directory, device, is_final):
    directory.mkdir(parents=True, exist_ok=True)
    f, compact, edge = enhancement(train, directory, fit=True)
    v, _, _ = enhancement(valid, directory)
    targets = truth_train.ravel()
    mask = targets >= 0
    adjacent = mask & np.roll(mask, 1) & f.year.ne(2010).to_numpy()
    boundary = base.new_model(300, 4, device, binary=True)
    boundary.fit(f.loc[adjacent, edge], (targets != np.roll(targets, 1))[adjacent].astype(int))
    if is_final:
        boundary.save_model(str(directory / "boundary.cbm"))
    columns, cats = metadata()
    weights = fit_weights(f.loc[mask], targets[mask])
    rows = []
    for name, (kind, balanced) in SPECS.items():
        names = list(dict.fromkeys(columns + compact)) if kind == "rich" else compact
        model = base.new_model(650, 6, device)
        base.log("Fitting", directory.name, name, int(mask.sum()), "years")
        model.fit(f.loc[mask, names], targets[mask], cat_features=[c for c in cats if c in names],
                  sample_weight=weights if balanced else None)
        if is_final:
            model.save_model(str(CACHE / (name + ".cbm")))
        prob, gate = base.model_scores(model, boundary, v)
        for i, params in enumerate(DECODERS):
            pred = decode(prob, gate, **params)
            rows.append(dict(candidate=name, decoder=i, errors=stratified_errors(truth_valid, pred),
                             metrics=all_metrics(v, truth_valid, pred) if is_final else {}))
    return rows


def training(frame, labels, device):
    train = frame.loc[frame.tabular_split.eq("train")].copy()
    validation = frame.loc[frame.tabular_split.eq("validation")].copy()
    groups = sorted(train.loc[train.in_class390_review, "split_group"].unique(),
                    key=lambda g:hashlib.sha256(("class390-fold1:" + g).encode()).digest())
    folds = {group:i % 3 for i, group in enumerate(groups)}
    atomic_json(OUT / "TRAINING_PROTOCOL.json", dict(**PROTOCOL, spatial_training_folds=folds,
                split_lock_sha256=sha(DATA/"SPLITS_LOCKED.json")))
    pooled = {}
    for k in range(3):
        held = train.split_group.map(folds).eq(k)
        tr = train[~held]
        va = train[held & train.in_class390_review]
        assert len(va) and set(va.split_group).isdisjoint(tr.split_group)
        for row in experiment(tr, va, base.truth_for(tr, labels), base.truth_for(va, labels),
                              CACHE / f"fold_{k}", device, False):
            key = row["candidate"], row["decoder"]
            pooled[key] = pooled.get(key, np.zeros(4, dtype=int)) + np.asarray(row["errors"])
    search = experiment(train, validation, base.truth_for(train, labels), base.truth_for(validation, labels),
                        OUT, device, True)
    for row in search:
        pos, poserr, neg, negerr = map(int, pooled[(row["candidate"], row["decoder"])])
        assert pos > 0 and neg > 0 and pos + neg == int(train.in_class390_review.sum())
        row["oof_class390"] = dict(open_years=pos,open_state_errors=poserr,other_years=neg,other_state_errors=negerr)
        m = row["metrics"]["all"]
        onset_error = (m["true_onsets"] + m["predicted_onsets"] - 2*m["exact_onsets"]) / m["complete_histories"]
        row["loss"] = (.50*(1-m["accuracy"]) + .15*(1-m["macro_f1"]) + .10*(1-m["active_open_land"]["f1"])
                       + .20*.5*(poserr/pos + negerr/neg) + .05*onset_error)
        row["params"] = DECODERS[row["decoder"]]
    winner = min(search, key=lambda r:(r["loss"],sum(r["params"].values()),r["candidate"]))
    shutil.copyfile(CACHE / (winner["candidate"] + ".cbm"), OUT / "classifier.cbm")
    atomic_json(OUT / "validation_search.json", search)
    files = dict(classifier="classifier.cbm",boundary="boundary.cbm",projections="projections.npz")
    atomic_json(OUT / "MODEL_LOCKED.json", dict(version="V12",classes=CLASSES,winner=winner,files=files,
        sha256={k:sha(OUT/v) for k,v in files.items()},split_sha256=sha(DATA/"SPLITS_LOCKED.json"),
        training_protocol_sha256=sha(OUT/"TRAINING_PROTOCOL.json"),implementation_sha256=sha(Path(__file__)),
        shared_inference_code_sha256=sha(Path(base.__file__)),encoder_sha256=base.read_json(base.MANIFEST)["encoder"]["sha256"],
        test_labels_used_for_selection=False, selection=PROTOCOL["loss"]))
    base.log("V12 model locked",winner["candidate"],winner["params"])


def load_models():
    lock = base.read_json(OUT / "MODEL_LOCKED.json")
    models = []
    for k, path in lock["files"].items():
        assert sha(OUT/path) == lock["sha256"][k]
        if k in ["classifier","boundary"]:
            m = CatBoostClassifier()
            m.load_model(str(OUT/path))
            models.append(m)
    return models, lock["winner"]["params"]


def predict(frame, models, params):
    enhanced, _, _ = enhancement(frame, OUT)
    return base.as_scores(frame, *base.model_scores(*models, enhanced), params)


def evaluate(frame, labels, models, params):
    t = frame[frame.tabular_split.eq("test")]
    result = predict(t, models, params)
    truth = base.truth_for(t, labels)
    table = result.merge(labels[[*KEY,"site_state"]],on=KEY,how="left",validate="one_to_one")
    fields = [*KEY,"tabular_split","cohort","original_spatial_block","in_conversion_review",
              "in_class390_review","community","prior_image_model_train_exposure"]
    table.merge(t[fields],on=KEY,validate="one_to_one").to_parquet(OUT/"test_predictions.parquet",index=False)
    test = all_metrics(t,truth,encode(result.predicted_state).reshape(-1,16))
    yale = table[table.plot_id.eq(YALE)].sort_values("year")
    assert len(yale)==16 and yale.site_state.eq("O").all()
    yale.to_csv(OUT/"heldout_yale.csv",index=False)
    split = base.read_json(DATA/"SPLITS_LOCKED.json")
    yard = frame[frame.block_group_geoid.eq(split["yard_block_group"])]
    yp = predict(yard,models,params)
    yp.merge(labels[[*KEY,"site_state"]],on=KEY,validate="one_to_one").to_parquet(OUT/"training_yard_diagnostic.parquet",index=False)
    yard_m = all_metrics(yard,base.truth_for(yard,labels),encode(yp.predicted_state).reshape(-1,16))["all"]
    pd.DataFrame([dict(cohort=k, **{a:b for a,b in v.items() if a!="active_open_land"}) for k,v in test.items()]).to_csv(OUT/"test_metrics.csv",index=False)
    pd.crosstab(table.site_state,table.predicted_state).reindex(index=CLASSES,columns=CLASSES,fill_value=0).to_csv(OUT/"test_confusion.csv")
    atomic_json(OUT/"RESULTS.json", dict(version="V12",test=test,train_yard_in_sample=yard_m,
                yale_diagnostic=dict(role="test; previously inspected sentinel",human="".join(yale.site_state),
                                     raw="".join(yale.annual_argmax),decoded="".join(yale.predicted_state),
                                     correct_O_years=int(yale.predicted_state.eq("O").sum())),
                validation=base.read_json(OUT/"MODEL_LOCKED.json")["winner"]["metrics"],
                split_counts=split["plots"],model_sha256=sha(OUT/"MODEL_LOCKED.json"),test_predictions_sha256=sha(OUT/"test_predictions.parquet")))
    base.log("Held-out evaluation complete",test["all"]["accuracy"],test["class390_review"]["accuracy"])


def requires_tensor_features(roster):
    return roster.in_conversion_review | roster.in_class390_review | roster.cohort.eq("switcher_reviewer")


def prepare_frame(roster, encoder, hidden, device):
    columns, _ = metadata()
    old = pd.read_parquet(base.LEGACY, columns=["plot_id",*columns])
    fresh = roster[requires_tensor_features(roster)].copy()
    parts = [old[~old.plot_id.isin(fresh.plot_id)]]
    for i, group in fresh.groupby(fresh.plot_id.map(base.shard_id)):
        parts.extend(base.encode_part(i,group.plot_id.tolist(),encoder,hidden,device))
    frame = pd.concat(parts,ignore_index=True).merge(roster,on="plot_id",validate="many_to_one")
    assert len(frame)==16*len(roster) and not frame.duplicated(KEY).any()
    return frame.sort_values(KEY).reset_index(drop=True)


def full_panel(encoder, hidden, inputs, device, models, params):
    roster = pd.read_parquet(base.COHORT, columns=["plot_id"])
    assert len(roster) == 488506 and roster.plot_id.is_unique
    roster["shard"] = roster.plot_id.map(base.shard_id)
    histories, replay = [], []
    seen = set()
    held = pd.read_parquet(OUT / "test_predictions.parquet", columns=[*KEY, "predicted_state"])
    held = held[held.plot_id.isin(roster.plot_id)]
    out = OUT / "parcel_year_scores_2010_2025.parquet"
    temp = out.with_suffix(".partial")
    model_hash = sha(OUT / "MODEL_LOCKED.json")
    writer = None
    try:
        for i, group in roster.groupby("shard"):
            # Each archive is reused from preparation or fetched on demand.
            if not base.tensor_path(i).exists():
                base.download(inputs["tensor_parts"][i], base.tensor_path(i))
            result = pd.concat([predict(f, models, params) for f in
                                base.encode_part(i, group.plot_id.tolist(), encoder, hidden, device)], ignore_index=True)
            assert not result.duplicated(KEY).any() and np.isfinite(result[base.PROBS].to_numpy()).all()
            np.testing.assert_allclose(result[base.PROBS].sum(axis=1), 1., atol=4e-7)
            grouped = result.sort_values(KEY).groupby("plot_id", sort=False)
            assert grouped.year.size().eq(16).all() and grouped.year.nunique().eq(16).all()
            hist = grouped.predicted_state.agg("".join).rename("replacement_history").reset_index()
            assert set(hist.plot_id) == set(group.plot_id) and not seen.intersection(hist.plot_id)
            seen.update(hist.plot_id)
            histories.append(hist)
            replay.append(result[[*KEY, "predicted_state"]].merge(held, on=KEY, validate="one_to_one",
                                                                  suffixes=("_panel", "_holdout")))
            table = pa.Table.from_pandas(result, preserve_index=False)
            if writer is None:
                schema = table.schema.with_metadata({**(table.schema.metadata or {}), b"version": b"V12",
                                                    b"model_lock_sha256": model_hash.encode()})
                writer = pq.ParquetWriter(temp, schema, compression="zstd")
            writer.write_table(table)
            if i % 4 == 0 or i == 127:
                base.log("Scored shard", i + 1, "of 128")
    finally:
        if writer:
            writer.close()
    assert pq.ParquetFile(temp).metadata.num_rows == len(roster) * 16 and seen == set(roster.plot_id)
    check = pd.concat(replay)
    assert len(check) == len(held) and not check.duplicated(KEY).any()
    diff = check.predicted_state_panel.ne(check.predicted_state_holdout)
    hist = pd.concat(histories).sort_values("plot_id")
    assert hist.replacement_history.str.fullmatch("[RNBCAYOV]{16}").all()
    hist.to_parquet(OUT / "parcel_histories_2010_2025.parquet", index=False)
    temp.replace(out)
    atomic_json(OUT / "SCORES_VERIFIED.json", dict(version="V12", plots=len(hist), years=16, rows=len(hist) * 16,
                shards=128, first_year=2010, last_year=2025, model_sha256=model_hash, cohort_sha256=sha(base.COHORT),
                histories_sha256=sha(OUT / "parcel_histories_2010_2025.parquet"), parcel_year_file_sha256=sha(out),
                heldout_years_replayed=len(check), heldout_label_disagreements=int(diff.sum())))
    base.log("Full panel verified", len(hist), "plots")



def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--device",choices=["cuda","cpu"],default="cuda")
    device=p.parse_args().device
    configure()
    if device=="cuda":
        assert torch.cuda.is_available()
        torch.set_float32_matmul_precision("highest")
    torch.set_num_threads(3)
    inputs=base.read_json(base.MANIFEST)
    split=base.read_json(DATA/"SPLITS_LOCKED.json")
    for k in ["labels","split_manifest"]:
        assert sha(DATA/(k+".parquet"))==split["files"][k]
    roster=pd.read_parquet(DATA/"split_manifest.parquet")
    enc=base.get_encoder(inputs,device)
    hidden=[]
    enc.cmap.register_forward_pre_hook(lambda _,a:hidden.append(a[0].detach().cpu().numpy()))
    if not (OUT/"RESULTS.json").exists():
        wanted=roster[roster.in_conversion_review | roster.in_class390_review]
        groups=sorted(set(wanted.plot_id.map(base.shard_id)))
        def fetch(i):
            return base.download(inputs["tensor_parts"][i],base.tensor_path(i))
        with ThreadPoolExecutor(max_workers=6) as pool:
            for j,_ in enumerate(pool.map(fetch,groups),1):
                if j%10==0:base.log("Fetched",j,"of",len(groups))
        frame=prepare_frame(roster,enc,hidden,device)
        if not (OUT/"MODEL_LOCKED.json").exists():
            fit_labels=pd.read_parquet(DATA/"labels.parquet",filters=[("tabular_split","in",["train","validation"])])
            training(frame,fit_labels,device)
        models,params=load_models()
        evaluate(frame,pd.read_parquet(DATA/"labels.parquet"),models,params)
        del frame
    models,params=load_models()
    full_panel(enc,hidden,inputs,device,models,params)


if __name__ == "__main__":
    main()
