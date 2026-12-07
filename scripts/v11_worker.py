"""Fit the V11 parcel classifier on frozen spatial splits and score the 2010–2025 cohort."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import itertools
import json
from pathlib import Path
import re
import shutil
import time

from catboost import CatBoostClassifier
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import torch

from cmap_temporal_model import ParcelTimeline
from context_cloud_common import atomic_json, sha
from rvr_model_features import decode, features
from rvr_model_frame import CLASSES, metadata
from rvr_model_inputs import CLOSE, HIDDEN, KEY, PREDICTOR_TENSORS, RESEARCH, ROOT
from rvr_model_metrics import encode, summarize

DATA = RESEARCH / "site_state_v11"
CACHE = DATA / "worker_cache"
TENSOR_FILES = {}
OUT = ROOT / "output/site-state-v11"
TABULAR = RESEARCH / "homework_v10_full/tabular"
LEGACY = RESEARCH / "site_state_reversal_v10/model_inputs.parquet"
COHORT = RESEARCH / "homework_cmap2010_v1/cohort.parquet"
MANIFEST = RESEARCH / "site_state_v7_full_panel_v1/full_inputs.json"
YEARS = np.arange(2010, 2026)
PROBS = ["p_" + c for c in CLASSES]
SPECS = {"history_rich": (650, 6), "history_compact": (650, 6)}
DECODERS = [dict(switch=s, reversal=r, adaptive=a)
            for s, r, a in itertools.product([0., .7, 1.5], [0., 1.5], [0., .7, 1.4])]


def log(*items):
    print(time.strftime("%H:%M:%S"), *items, flush=True)


def read_json(path):
    return json.loads(path.read_bytes())


def shard_id(pid):
    return int(hashlib.md5(pid.encode()).hexdigest()[:8], 16) % 128


def download(pointer, path):
    from google.cloud import storage
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and sha(path) == pointer["sha256"]:
        return path
    bucket, obj = pointer["uri"].removeprefix("gs://").split("/", 1)
    generation = int(pointer["generation"]) if "generation" in pointer else None
    blob = storage.Client().bucket(bucket).blob(obj, generation=generation)
    partial = path.with_suffix(".downloading")
    blob.download_to_filename(partial, if_generation_match=generation, timeout=240)
    assert partial.stat().st_size == pointer["bytes"] and sha(partial) == pointer["sha256"], path
    partial.replace(path)
    return path


def tensor_path(i):
    return TENSOR_FILES.get(i, CACHE / "tensors" / f"part_{i:03}.npz")


def get_encoder(inputs, device):
    checkpoint_path = CACHE / "encoder.pt"
    download(inputs["encoder"], checkpoint_path)
    return load_encoder(checkpoint_path, inputs, device)


def load_encoder(checkpoint_path, inputs, device):
    checkpoint = torch.load(checkpoint_path, map_location="cpu", weights_only=False)
    assert checkpoint["source_panel_identity"] == inputs["panel_identity"]
    spec = checkpoint["spec"]
    model = ParcelTimeline(len(spec["numeric"]), len(spec["categorical"]),
                           len(spec["cmap_classes"]), checkpoint["config"])
    model.load_state_dict(checkpoint["state_dict"])
    model.eval().to(device)
    return model


def encode_part(i, ids, encoder, hidden, device):
    names, cats = metadata()
    tab = pd.read_parquet(TABULAR / f"shard={i}", filters=[("plot_id", "in", list(ids))])
    assert set(ids) == set(tab.plot_id) and len(tab) == 16 * len(ids)
    for column in tab.columns:
        if column in cats:
            tab[column] = tab[column].astype("string").fillna("__MISSING__").astype(str)
        elif column != "plot_id":
            tab[column] = pd.to_numeric(tab[column], errors="raise").astype(np.float32)
    tab = tab.set_index(KEY)
    with np.load(tensor_path(i), allow_pickle=False) as archive:
        plots = archive["plot_ids"].astype(str)
        selected = np.flatnonzero(np.isin(plots, list(ids)))
        assert set(plots[selected]) == set(ids) and len(selected) == len(ids)
        arrays = {key: archive[key] for key in PREDICTOR_TENSORS}
        for start in range(0, len(selected), 384):
            ix = selected[start:start + 384]
            batch = {k: torch.from_numpy(v[ix]).to(device) for k, v in arrays.items()}
            batch["image_features"] = batch["image_features"].float()
            with torch.inference_mode():
                encoder(batch)
            h = pd.DataFrame(hidden.pop().reshape(-1, len(HIDDEN)), columns=HIDDEN)
            close = pd.DataFrame(batch["image_features"][:, :, 0, :].cpu().numpy().reshape(-1, len(CLOSE)), columns=CLOSE)
            frame = pd.concat([h, close], axis=1)
            frame["close_image_available"] = arrays["image_available"][ix, :, 0].ravel().astype(np.float32)
            frame["plot_id"] = np.repeat(plots[ix], 16)
            frame["year"] = arrays["years"][ix].ravel()
            assert (frame.year.to_numpy().reshape(-1, 16) == YEARS).all()
            joined = frame.join(tab, on=KEY, validate="one_to_one").sort_values(KEY).reset_index(drop=True)
            yield joined[["plot_id", *names]]


def prepare_frame(roster, encoder, hidden, device):
    names, _ = metadata()
    old = pd.read_parquet(LEGACY, columns=["plot_id", *names])
    new = roster.loc[roster.in_conversion_review, ["plot_id"]].copy()
    new["shard"] = new.plot_id.map(shard_id)
    parts = [old[~old.plot_id.isin(new.plot_id)]]
    for i, group in new.groupby("shard"):
        parts.extend(encode_part(i, group.plot_id.tolist(), encoder, hidden, device))
    frame = pd.concat(parts, ignore_index=True).merge(roster, on="plot_id", validate="many_to_one")
    assert len(frame) == 16 * len(roster) and not frame.duplicated(KEY).any()
    return frame.sort_values(KEY).reset_index(drop=True)


def new_model(iterations, depth, device, binary=False):
    options = {} if binary else {"classes_count": len(CLASSES)}
    return CatBoostClassifier(iterations=iterations, depth=depth, task_type="GPU" if device == "cuda" else "CPU",
                              loss_function="Logloss" if binary else "MultiClass", learning_rate=.055,
                              l2_leaf_reg=12, random_seed=3821, thread_count=5, allow_writing_files=False,
                              verbose=False, border_count=32, one_hot_max_size=64, max_ctr_complexity=1,
                              **options)


def truth_for(frame, labels):
    joined = frame[KEY].merge(labels[[*KEY, "site_state"]], on=KEY, how="left", validate="one_to_one")
    return encode(joined.site_state).reshape(-1, 16)


def onset_set(row):
    # This treatment records the first C, or R for a direct transition.
    states = "".join(CLASSES[k] if k >= 0 else "?" for k in row)
    return {(m.start() + 1) for m in re.finditer(r"V(?=C*R)", states)}


def metrics(frame, truth, prediction):
    roster = frame.iloc[::16]
    reviewed = roster.in_conversion_review.to_numpy(dtype=bool)
    masks = {"all": np.ones(len(roster), dtype=bool), "conversion_review": reviewed, "historical": ~reviewed,
             "conversion_review_encoder_unexposed": reviewed & ~roster.prior_image_model_train_exposure.eq(True).to_numpy(dtype=bool)}
    result = {}
    for name, mask in masks.items():
        if not mask.any():
            continue
        y, p = truth[mask], prediction[mask]
        summary = summarize(y, p, np.zeros((len(y), 14), dtype=bool))
        totals = dict(complete_histories=0, true_onsets=0, predicted_onsets=0, exact_onsets=0)
        for a, b in zip(y, p):
            if (a < 0).any():
                continue
            left, right = onset_set(a), onset_set(b)
            totals["complete_histories"] += 1
            totals["true_onsets"] += len(left)
            totals["predicted_onsets"] += len(right)
            totals["exact_onsets"] += len(left & right)
        result[name] = dict(**summary, **totals)
    return result


def objective(m):
    # Validate both annual use and the timing of transitions. Count complete audit histories only for onsets.
    loss = 0.
    for group, weight in [("all", .75), ("conversion_review", .25)]:
        row = m[group]
        missing = row["true_onsets"] + row["predicted_onsets"] - 2 * row["exact_onsets"]
        loss += weight * (1 - row["accuracy"] + .04 * missing / max(1, row["complete_histories"])
                          + .01 * (1 - row["macro_f1"]))
    return loss


def model_scores(classifier, boundary, frame):
    prob = classifier.predict_proba(frame[classifier.feature_names_], thread_count=5).reshape(-1, 16, len(CLASSES))
    gate = boundary.predict_proba(frame[boundary.feature_names_], thread_count=5)[:, 1].reshape(-1, 16).clip(.001, .999)
    assert np.isfinite(prob).all() and np.isfinite(gate).all()
    return prob, gate


def as_scores(frame, prob, gate, params):
    assigned = decode(prob, gate, **params)
    result = frame[KEY].copy()
    result["year"] = result.year.astype("int16")
    result["predicted_state"] = np.array(CLASSES)[assigned.ravel()]
    result["annual_argmax"] = np.array(CLASSES)[prob.argmax(axis=2).ravel()]
    result["boundary_score"] = gate.ravel().astype("float32")
    for j, c in enumerate(PROBS):
        result[c] = prob[:, :, j].ravel().astype("float32")
    return result


def training(frame, labels, device):
    fit = frame[frame.tabular_split.isin(["train", "validation"])].copy()
    enhanced, compact, edge = features(fit, fit=True, directory=OUT)
    t = truth_for(fit, labels).ravel()
    train = fit.tabular_split.eq("train").to_numpy() & (t >= 0)
    pairs = train & np.roll(train, 1) & fit.year.ne(2010).to_numpy()
    boundary = new_model(300, 4, device, binary=True)
    boundary.fit(enhanced.loc[pairs, edge], (t != np.roll(t, 1))[pairs].astype(int))
    boundary.save_model(str(OUT / "boundary.cbm"))
    v = enhanced[enhanced.tabular_split.eq("validation")]
    truth = truth_for(v, labels)
    names, cats = metadata()
    search = []
    for name, (iterations, depth) in SPECS.items():
        cols = list(dict.fromkeys(names + compact)) if name == "history_rich" else compact
        model = new_model(iterations, depth, device)
        log("Fitting", name, int(train.sum()), "labeled years", len(cols), "predictors")
        # Each year receives equal weight across cohorts. Clustered rail parcels contribute once each.
        model.fit(enhanced.loc[train, cols], t[train], cat_features=[c for c in cats if c in cols])
        model.save_model(str(CACHE / (name + ".cbm")))
        prob, gate = model_scores(model, boundary, v)
        for params in DECODERS:
            m = metrics(v, truth, decode(prob, gate, **params))
            search.append(dict(candidate=name, params=params, metrics=m, loss=objective(m)))
    winner = min(search, key=lambda x: (x["loss"], sum(x["params"].values()), x["candidate"]))
    shutil.copyfile(CACHE / (winner["candidate"] + ".cbm"), OUT / "classifier.cbm")
    atomic_json(OUT / "validation_search.json", search)
    files = dict(classifier="classifier.cbm", boundary="boundary.cbm", projections="projections.npz")
    atomic_json(OUT / "MODEL_LOCKED.json", dict(version="V11", classes=CLASSES, winner=winner, files=files,
                sha256={n: sha(OUT / p) for n, p in files.items()}, split_sha256=sha(DATA / "SPLITS_LOCKED.json"),
                implementation_sha256=sha(Path(__file__)), encoder_sha256=read_json(MANIFEST)["encoder"]["sha256"],
                input_schema_sha256=sha(ROOT / "output/site-state-reversal-v10/input_schema.json"),
                test_labels_used_for_selection=False,
                selection="Minimum validation loss over two CatBoost fits and 18 decoding configurations, weighted 75% all plots and 25% reviewed conversions. Loss uses annual errors, exact conversion onset errors and macro-F1."))
    log("Model locked", winner["candidate"], winner["params"])


def load_models():
    lock = read_json(OUT / "MODEL_LOCKED.json")
    for name, digest in lock["sha256"].items():
        assert digest == sha(OUT / lock["files"][name])
    models = []
    for key in ["classifier", "boundary"]:
        model = CatBoostClassifier()
        model.load_model(str(OUT / lock["files"][key]))
        models.append(model)
    return models, lock["winner"]["params"]


def predict(frame, models, params):
    enhanced, _, _ = features(frame, directory=OUT)
    prob, gate = model_scores(*models, enhanced)
    return as_scores(frame, prob, gate, params)


def evaluate(frame, labels, models, params):
    t = frame[frame.tabular_split.eq("test")]
    pred = predict(t, models, params)
    merged = pred.merge(labels[[*KEY, "site_state"]], on=KEY, how="left", validate="one_to_one")
    merged = merged.merge(t[[*KEY, "tabular_split", "cohort", "original_spatial_block", "in_conversion_review",
                             "prior_image_model_train_exposure"]], on=KEY, validate="one_to_one")
    merged.to_parquet(OUT / "test_predictions.parquet", index=False)
    test = metrics(t, truth_for(t, labels), encode(merged.predicted_state).reshape(-1, 16))
    split = read_json(DATA / "SPLITS_LOCKED.json")
    yard = frame.loc[frame.block_group_geoid.eq(split["yard_block_group"])]
    yard_pred = predict(yard, models, params)
    yard_metrics = metrics(yard, truth_for(yard, labels), encode(yard_pred.predicted_state).reshape(-1, 16))["all"]
    yard_pred.merge(labels[[*KEY, "site_state"]], on=KEY, validate="one_to_one").to_parquet(
        OUT / "training_yard_diagnostic.parquet", index=False)
    table = [dict(cohort=n, **v) for n, v in test.items()]
    pd.DataFrame(table).to_csv(OUT / "test_metrics.csv", index=False)
    atomic_json(OUT / "RESULTS.json", dict(version="V11", test=test, train_yard_in_sample=yard_metrics,
                validation=read_json(OUT / "MODEL_LOCKED.json")["winner"]["metrics"], split_counts=split["plots"],
                model_sha256=sha(OUT / "MODEL_LOCKED.json"), test_predictions_sha256=sha(OUT / "test_predictions.parquet")))
    log("Held-out evaluation complete", test["all"]["accuracy"], test["conversion_review"]["accuracy"])


def full_panel(encoder, hidden, inputs, device, models, params):
    roster = pd.read_parquet(COHORT, columns=["plot_id"])
    assert len(roster) == 488506 and roster.plot_id.is_unique
    roster["shard"] = roster.plot_id.map(shard_id)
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
            if not tensor_path(i).exists():
                download(inputs["tensor_parts"][i], tensor_path(i))
            result = pd.concat([predict(f, models, params) for f in
                                encode_part(i, group.plot_id.tolist(), encoder, hidden, device)], ignore_index=True)
            assert not result.duplicated(KEY).any() and np.isfinite(result[PROBS].to_numpy()).all()
            np.testing.assert_allclose(result[PROBS].sum(axis=1), 1., atol=4e-7)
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
                schema = table.schema.with_metadata({**(table.schema.metadata or {}), b"version": b"V11",
                                                    b"model_lock_sha256": model_hash.encode()})
                writer = pq.ParquetWriter(temp, schema, compression="zstd")
            writer.write_table(table)
            if i % 4 == 0 or i == 127:
                log("Scored shard", i + 1, "of 128")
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
    atomic_json(OUT / "SCORES_VERIFIED.json", dict(version="V11", plots=len(hist), years=16, rows=len(hist) * 16,
                shards=128, first_year=2010, last_year=2025, model_sha256=model_hash, cohort_sha256=sha(COHORT),
                histories_sha256=sha(OUT / "parcel_histories_2010_2025.parquet"), parcel_year_file_sha256=sha(out),
                heldout_years_replayed=len(check), heldout_label_disagreements=int(diff.sum())))
    log("Full panel verified", len(hist), "plots")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--device", choices=["cpu", "cuda"], default="cuda")
    args = p.parse_args()
    if args.device == "cuda":
        assert torch.cuda.is_available(), "A working CUDA GPU is required for this invocation."
        torch.set_float32_matmul_precision("highest")
    torch.set_num_threads(3)
    OUT.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    inputs = read_json(MANIFEST)
    lock = read_json(DATA / "SPLITS_LOCKED.json")
    for name in ["split_manifest", "labels"]:
        assert sha(DATA / (name + ".parquet")) == lock["files"][name]
    roster = pd.read_parquet(DATA / "split_manifest.parquet")
    encoder = get_encoder(inputs, args.device)
    hidden = []
    encoder.cmap.register_forward_pre_hook(lambda _, a: hidden.append(a[0].detach().cpu().numpy()))
    if not (OUT / "RESULTS.json").exists():
        groups = sorted(set(roster.loc[roster.in_conversion_review, "plot_id"].map(shard_id)))
        def fetch(i):
            return download(inputs["tensor_parts"][i], tensor_path(i))
        log("Fetching", len(groups), "frozen predictor archives for training")
        with ThreadPoolExecutor(max_workers=6) as pool:
            for j, _ in enumerate(pool.map(fetch, groups), 1):
                if j % 10 == 0:
                    log("Fetched", j, "of", len(groups))
        frame = prepare_frame(roster, encoder, hidden, args.device)
        # Only labels in training and validation partitions enter the model-selection process.
        fit_labels = pd.read_parquet(DATA / "labels.parquet", filters=[("tabular_split", "in", ["train", "validation"])])
        if not (OUT / "MODEL_LOCKED.json").is_file():
            training(frame, fit_labels, args.device)
        models, params = load_models()
        evaluate(frame, pd.read_parquet(DATA / "labels.parquet"), models, params)
        del frame
    models, params = load_models()
    full_panel(encoder, hidden, inputs, args.device, models, params)


if __name__ == "__main__":
    main()
