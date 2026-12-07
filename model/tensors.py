"""Build V12 predictor tensor shards from local annual crops and verified panel tables."""
import argparse
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]
from context_cloud_common import atomic_json, sha
from chicago_infill.local_drive import locked_state


class BlobReader:
    def __init__(self, db, members):
        self.db, self.members = db, members

    def read(self, name):
        checksum = self.members[name]
        row = self.db.execute("SELECT content FROM blobs WHERE sha256=?", (checksum,)).fetchone()
        if row is None:
            raise ValueError(f"Missing local image content {checksum}. Finish the imagery step.")
        return row[0]


def local_archive(stores, row, view):
    members = {row[view + "_member"]: row[view + "_image_sha256"]}
    if isinstance(row.get(view + "_mask_member"), str) and isinstance(row.get(view + "_mask_sha256"), str):
        members[row[view + "_mask_member"]] = row[view + "_mask_sha256"]
    return BlobReader(stores[int(row["year"])], members)


def build(args):
    import numpy as np
    import pandas as pd
    import torch
    from cmap_temporal_data import encode_frame
    from cmap_temporal_images import FrozenImages
    from cmap_temporal_model import ParcelTimeline

    prepared = json.loads((args.panel / "PANEL_READY.json").read_bytes())
    checksum = sha(args.checkpoint)
    if checksum.lower() != args.checkpoint_sha256.lower():
        raise ValueError("Temporal checkpoint differs from the supplied SHA-256")
    checkpoint = torch.load(args.checkpoint, map_location="cpu", weights_only=True)
    spec, config = checkpoint["spec"], checkpoint["config"]
    if (spec != prepared["spec"] or config != prepared["config"] or
        prepared["years"] != list(range(2010, 2026)) or config["panel_partitions"] != 128):
        raise ValueError("Prepare the 2010–2025 V12 panel using the frozen checkpoint's preprocessing")
    count = config["panel_partitions"]
    wanted = args.part if args.part is not None else range(count)
    if any(i < 0 or i >= count for i in wanted):
        raise ValueError("Shard number outside 0–127")
    model = ParcelTimeline(len(spec["numeric"]), len(spec["categorical"]), len(spec["cmap_classes"]), config)
    model.load_state_dict(checkpoint["state_dict"])
    model.eval().to(args.device)
    identity = dict(checkpoint_sha256=checksum, panel_ready_sha256=sha(args.panel / "PANEL_READY.json"),
                    torch_version=str(torch.__version__), device=args.device)
    args.output.mkdir(parents=True, exist_ok=True)
    with locked_state(args.output / "build.json", busy_message="Another tensor build is writing here."), ExitStack() as stack:
        progress = args.output / "build.json"
        state = json.loads(progress.read_bytes()) if progress.is_file() else dict(identity=identity, parts={})
        if state["identity"] != identity:
            raise ValueError("Tensor build inputs changed. Choose a separate output directory.")
        atomic_json(progress, state)
        stores = {}
        for year in prepared["years"]:
            uri = (args.images / f"year_{year}.sqlite3").resolve().as_uri() + "?mode=ro"
            stores[year] = stack.enter_context(closing(sqlite3.connect(uri, uri=True)))
        cache = stack.enter_context(closing(FrozenImages(args.output / "features.sqlite3", checkpoint["encoder_identity"],
            model, args.device, minimum_free_gib=config["minimum_free_gib"])))
        from functools import partial
        cache.archive = partial(local_archive, stores)
        for shard in wanted:
            key = str(shard)
            part = args.output / f"part_{shard:03d}.npz"
            if key in state["parts"]:
                if sha(part) != state["parts"][key]["sha256"]:
                    raise ValueError(f"Completed tensor shard changed: {part}")
                continue
            pieces = []
            for year in prepared["years"]:
                paths = sorted((args.panel / str(year) / f"shard={shard}").glob("*.parquet"))
                if not paths:
                    raise ValueError(f"Missing year {year}, shard {shard} in prepared panel")
                for path in paths:
                    if sha(path) != prepared["files"][path.relative_to(args.panel).as_posix()]:
                        raise ValueError(f"Prepared panel file changed: {path}")
                    pieces.append(pd.read_parquet(path))
            batch = encode_frame(pd.concat(pieces, ignore_index=True), spec, config, prepared["years"])
            del pieces
            batch = cache.fill(batch)
            arrays = {k: v for k, v in batch.items() if isinstance(v, np.ndarray)}
            arrays["image_features"] = arrays["image_features"].astype(np.float16)
            arrays["plot_ids"] = np.array(batch["plot_ids"], dtype="U")
            with part.with_suffix(".partial").open("wb") as stream:
                np.savez(stream, **arrays)
            part.with_suffix(".partial").replace(part)
            state["parts"][key] = dict(path=part.name, bytes=part.stat().st_size, sha256=sha(part))
            atomic_json(progress, state)
            print(f"Built {part.name} ({len(arrays['plot_ids']):,} plots)", flush=True)
        if len(state["parts"]) == count:
            encoder_path = args.checkpoint.resolve()
            try:
                encoder_location = Path(os.path.relpath(encoder_path, args.output.resolve())).as_posix()
            except ValueError:  # Separate Windows volumes.
                encoder_location = str(encoder_path)
            result = dict(kind="rebuilt_v12_inputs", build=identity,
                panel_identity=checkpoint["source_panel_identity"], prepared_panel_identity=prepared["identity"],
                encoder=dict(path=encoder_location, bytes=encoder_path.stat().st_size, sha256=checksum),
                tensor_parts=[state["parts"][str(i)] for i in range(count)])
            atomic_json(args.output / "full_inputs.json", result)
            print(args.output / "full_inputs.json")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--panel", type=Path, required=True, help="Prepared CMAP panel containing PANEL_READY.json")
    p.add_argument("--images", type=Path, required=True, help="Local year SQLite files produced by imagery.py")
    p.add_argument("--checkpoint", type=Path, required=True, help="Trained temporal encoder for this release")
    p.add_argument("--checkpoint-sha256", required=True, help="encoder.sha256 from the original V12 input manifest")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    p.add_argument("--part", type=int, nargs="+", help="Build selected shards. Default builds all 128.")
    build(p.parse_args())


if __name__ == "__main__":
    main()
