"""Fit or apply the paper's V12 classifier to complete 2010–2025 plot histories."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile

HERE = Path(__file__).resolve().parent
RELEASE = HERE / "release"
sys.path.insert(0, str(HERE.parent / "scripts"))


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(path, expected):
    if not path.is_file():
        raise FileNotFoundError(f"Missing input: {path}")
    if digest(path) != expected:
        raise ValueError(f"SHA-256 mismatch: {path}")
    return path


def artifact(pointer, directory, object_name, bucket, cache):
    """Accept a local verified artifact or read the same bytes from a shared bucket."""
    local = directory / pointer.get("path", object_name)
    if local.exists():
        return verify(local, pointer["sha256"])
    remote = bucket.rstrip("/") + "/" + object_name if bucket else pointer.get("uri")
    if not remote:
        raise FileNotFoundError(f"Missing {local}. Supply its shared bucket with --bucket or restore the file.")
    if not remote.startswith("gs://") or "/" not in remote[5:]:
        raise ValueError(f"Expected gs://BUCKET/path for {object_name}")
    target = cache / pointer["sha256"]
    if target.exists():
        return verify(target, pointer["sha256"])
    from google.cloud import storage

    target.parent.mkdir(parents=True, exist_ok=True)
    name, key = remote[5:].split("/", 1)
    generation = pointer.get("generation") if not bucket else None
    blob = storage.Client().bucket(name).blob(key, generation=int(generation) if generation else None)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        blob.download_to_filename(str(temporary), if_generation_match=int(generation) if generation else None)
        verify(temporary, pointer["sha256"])
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def check_split():
    split = read(RELEASE / "SPLITS_LOCKED.json")
    for name in ("labels", "split_manifest", "withheld_legacy"):
        verify(RELEASE / (name + ".parquet"), split["files"][name])


def check_reviewer_split(directory):
    lock = read(directory / "SPLITS_LOCKED.json")
    verify(RELEASE / "SPLITS_LOCKED.json", lock["base_split_sha256"])
    for name in ("split_manifest", "labels", "held_reviews"):
        verify(directory / (name + ".parquet"), lock["files"][name])


def checkpoint(directory):
    lock = read(directory / "MODEL_LOCKED.json")
    for key, name in {"classifier":"classifier.cbm", "boundary":"boundary.cbm", "projections":"projections.npz"}.items():
        if lock["files"][key] != name:
            raise ValueError(f"Unexpected checkpoint member: {key}")
        verify(directory / name, lock["sha256"][key])
    frozen_receipt = RELEASE / "SPLITS_LOCKED.json"
    if lock["split_sha256"] != digest(frozen_receipt):
        split_receipt = directory / "SPLITS_LOCKED.json"
        verify(split_receipt, lock["split_sha256"])
        verify(frozen_receipt, read(split_receipt)["base_split_sha256"])
    verify(directory / "TRAINING_PROTOCOL.json", lock["training_protocol_sha256"])
    results = read(directory / "RESULTS.json")
    verify(directory / "MODEL_LOCKED.json", results["model_sha256"])
    verify(directory / "test_predictions.parquet", results["test_predictions_sha256"])
    return lock


def model_runtime():
    import rvr_model_frame
    import v12_worker as v12

    rvr_model_frame.OUT = RELEASE  # metadata() reads the released input_schema.json
    v12.DATA = RELEASE
    return v12


def load_fitted(v12, directory, lock):
    from catboost import CatBoostClassifier

    models = []
    for key in ("classifier", "boundary"):
        model = CatBoostClassifier()
        model.load_model(str(directory / lock["files"][key]))
        models.append(model)
    return models, lock["winner"]["params"]


def example():
    import pandas as pd

    v12 = model_runtime()
    v12.OUT = RELEASE
    check_split()
    fitted, params = load_fitted(v12, RELEASE, checkpoint(RELEASE))
    frame = pd.read_parquet(HERE / "example/fillmore-features.parquet")
    result = v12.predict(frame, fitted, params)
    expected = pd.read_csv(HERE / "example/fillmore-states.csv")
    pd.testing.assert_frame_equal(result[["year", "predicted_state"]].reset_index(drop=True),
                                  expected, check_dtype=False)
    print(result[["year", "predicted_state"]].to_string(index=False))
    print("All 16 states match the released V12 panel for 2503 W Fillmore St.")


def run(args, work):
    import pandas as pd
    import torch

    v12 = model_runtime()
    base = v12.base
    training = args.stage == "fit"
    v12.OUT = work
    v12.CACHE = work / "work"
    base.TABULAR = args.data_root / "tabular"
    base.LEGACY = args.data_root / "legacy_features.parquet"
    base.COHORT = args.data_root / "cohort.parquet"
    base.MANIFEST = args.manifest or RELEASE / "inputs.json"
    defaults = read(RELEASE / "inputs.json")
    inputs = read(base.MANIFEST)
    if len(inputs["tensor_parts"]) != 128 or inputs["panel_identity"] != defaults["panel_identity"]:
        raise ValueError("Expected the V12 source panel and its 128 ordered tensor parts.")
    if inputs["encoder"]["sha256"] != defaults["encoder"]["sha256"]:
        raise ValueError("The prepared features require the frozen V12 encoder.")

    torch.set_num_threads(3)
    if args.device == "cuda":
        if not torch.cuda.is_available():
            raise ValueError("CUDA is unavailable. Use --device cpu or a CUDA-enabled runtime.")
        torch.set_float32_matmul_precision("highest")
    check_split()
    label_release = getattr(args, "label_release", None)
    if label_release:
        check_reviewer_split(label_release)
        v12.DATA = label_release
        shutil.copyfile(label_release / "SPLITS_LOCKED.json", work / "SPLITS_LOCKED.json")
    roster = pd.read_parquet(v12.DATA / "split_manifest.parquet")
    if training:
        reviewed = roster[v12.requires_tensor_features(roster)]
        shards = sorted(set(reviewed.plot_id.map(base.shard_id)))
    else:
        shards = list(range(128))
        lock = checkpoint(args.model_dir)
        for name in ("MODEL_LOCKED.json", "TRAINING_PROTOCOL.json", "RESULTS.json",
                     "test_predictions.parquet", *lock["files"].values()):
            shutil.copyfile(args.model_dir / name, work / name)
        if lock["split_sha256"] != digest(RELEASE / "SPLITS_LOCKED.json"):
            shutil.copyfile(args.model_dir / "SPLITS_LOCKED.json", work / "SPLITS_LOCKED.json")

    # Reject extra Parquet parts as well as missing/changed parts. The reader
    # opens each entire shard directory, so a stale extra file would affect it.
    tables = read(RELEASE / "tables.json")
    for shard in shards:
        prefix = f"tabular/shard={shard}/"
        expected = {k for k in tables if k.startswith(prefix)}
        actual = {p.relative_to(args.data_root).as_posix() for p in (args.data_root / prefix).rglob("*.parquet")}
        if actual != expected:
            raise ValueError(f"Restore all released Parquet parts in {args.data_root / prefix}")
        for key in expected:
            verify(args.data_root / key, tables[key])
    table = "legacy_features.parquet" if training else "cohort.parquet"
    verify(args.data_root / table, tables[table])

    origin = args.manifest.parent if args.manifest else args.data_root
    cache = args.cache or args.data_root / ".v12-cache"
    encoder_path = artifact(inputs["encoder"], origin, "encoder.pt", args.bucket, cache)
    def get_part(i):
        return artifact(inputs["tensor_parts"][i], origin, f"tensors/part_{i:03}.npz", args.bucket, cache)

    with ThreadPoolExecutor(max_workers=4) as pool:
        base.TENSOR_FILES = dict(zip(shards, pool.map(get_part, shards), strict=True))
    encoder = base.load_encoder(encoder_path, inputs, args.device)
    hidden = []
    hook = encoder.cmap.register_forward_pre_hook(lambda _, values: hidden.append(values[0].detach().cpu().numpy()))
    try:
        if training:
            frame = v12.prepare_frame(roster, encoder, hidden, args.device)
            fit_labels = pd.read_parquet(v12.DATA / "labels.parquet", filters=[("tabular_split", "in", ["train","validation"])])
            v12.training(frame, fit_labels, args.device)
            models, params = load_fitted(v12, work, read(work / "MODEL_LOCKED.json"))
            v12.evaluate(frame, pd.read_parquet(v12.DATA / "labels.parquet"), models, params)
            shutil.rmtree(v12.CACHE)  # temporary fold checkpoints in this invocation's scratch directory
        else:
            models, params = load_fitted(v12, work, lock)
            v12.full_panel(encoder, hidden, inputs, args.device, models, params)
    finally:
        hook.remove()
    (work / "INPUTS_USED.json").write_text(json.dumps({
        "stage": args.stage, "manifest_sha256": digest(base.MANIFEST),
        "tables_sha256": digest(RELEASE / "tables.json"), "device": args.device,
        "encoder_sha256": inputs["encoder"]["sha256"],
        "matches_archived_tensors": all(inputs["tensor_parts"][i]["sha256"] == defaults["tensor_parts"][i]["sha256"]
                                       for i in shards),
    }, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    stages = parser.add_subparsers(dest="stage", required=True)
    stages.add_parser("check", help="Verify the released checkpoint, labels, split, and held-out predictions")
    stages.add_parser("example", help="Score the bundled parcel and compare with the released states")
    for stage in ("fit", "score"):
        p = stages.add_parser(stage, help="Train and evaluate V12" if stage == "fit" else "Score the fixed cohort")
        p.add_argument("--data-root", type=Path, required=True, help="Directory containing the companion tables and optional tensors")
        p.add_argument("--output", type=Path, required=True, help="New result directory")
        p.add_argument("--manifest", type=Path, help="Alternative inputs.json; local pointers resolve relative to its directory")
        p.add_argument("--bucket", help="gs://bucket/optional-prefix containing encoder.pt and tensors/part_NNN.npz")
        p.add_argument("--cache", type=Path, help="Directory to keep verified bucket downloads")
        p.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
        if stage == "score":
            p.add_argument("--model-dir", type=Path, default=RELEASE, help="Released checkpoint or a completed fit directory")
        else:
            p.add_argument("--label-release", type=Path, help="Private model/ dataset from a published reviewer release")
    args = parser.parse_args()
    if args.stage == "check":
        check_split()
        checkpoint(RELEASE)
        print("Verified V12 model weights, training protocol, labels, split, and held-out predictions.")
        return
    if args.stage == "example":
        example()
        return
    if args.output.exists():
        parser.error(f"Choose a new output directory. Already exists: {args.output}")
    if args.bucket and not args.bucket.startswith("gs://"):
        parser.error("--bucket must start with gs://")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as temporary:
        work = Path(temporary) / "results"
        work.mkdir()
        run(args, work)
        if args.output.exists():
            raise FileExistsError(args.output)
        work.rename(args.output)
    print(f"Saved {args.stage} results in {args.output}")


if __name__ == "__main__":
    main()
