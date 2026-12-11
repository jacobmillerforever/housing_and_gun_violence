"""Build private, versioned V12 supervision from a published reviewer snapshot."""

import argparse
import hashlib
import json
from pathlib import Path
import tempfile

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = Path("data/private/reviewer-labels")
INDEX = PRIVATE / "switcher-splits-v1"
YEARS = range(2010, 2026)
KEY = ["plot_id", "year"]
ROLES = {"train", "validation", "test"}
STATES = set("RNBCAYOV")


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(path, expected):
    if sha(path) != expected:
        raise ValueError(f"Input checksum mismatch: {path}")


def read_json(path):
    return json.loads(path.read_bytes())


def write_json(path, data):
    path.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def indexed_plots(frame, column="plot_id"):
    result = frame.set_index(column)
    if not result.index.is_unique or result.index.hasnans:
        raise ValueError("Expected exactly one row per plot")
    return result


def verify_base(workspace):
    base = workspace / "model/release"
    lock = read_json(base / "SPLITS_LOCKED.json")
    for name, expected in lock["files"].items():
        verify(base / (name + ".parquet"), expected)
    return base


class Components:
    """Join plots that share a frozen group, grid cell, entity, or image."""

    def __init__(self, ids):
        self.parents = {pid: pid for pid in ids}
        self.first = {}

    def root(self, pid):
        while self.parents[pid] != pid:
            self.parents[pid] = self.parents[self.parents[pid]]
            pid = self.parents[pid]
        return pid

    def link(self, domain, pairs):
        for pid, value in pairs:
            if pd.isna(value):
                continue
            other = self.first.setdefault((domain, value), pid)
            if other != pid:
                a, b = sorted((self.root(pid), self.root(other)))
                self.parents[b] = a


def build_index(workspace, destination):
    base = verify_base(workspace)
    source = workspace / "data/interim/research/cmap_training_sample_v1"
    switchers_file = workspace / "sites/chicago-land/dist/assets/switchers.json"
    switchers = indexed_plots(pd.DataFrame(read_json(switchers_file)["plots"]), "id")
    old = indexed_plots(pd.read_parquet(base / "split_manifest.parquet"))
    withheld = set(pd.read_parquet(base / "withheld_legacy.parquet").plot_id)
    ids = sorted(set(old.index) | set(switchers.index))
    connected = Components(ids)
    connected.link("frozen", old.split_group.items())
    connected.link("grid", old.original_spatial_block.items())
    labels = pd.read_parquet(base / "labels.parquet", columns=["plot_id", "image_sha256_label"])
    connected.link("image", labels.itertuples(index=False, name=None))
    source_hashes = {}

    def source_rows(relative, receipt, columns):
        path = source / relative
        expected = read_json(source / receipt)["sha256"]
        verify(path, expected)
        source_hashes[relative] = expected
        return pd.read_parquet(path, columns=["plot_id", *columns], filters=[("plot_id", "in", ids)])

    broad = indexed_plots(source_rows("split_manifest.parquet", "SPLITS_READY.json",
                          ["evaluation_component_id", "prior_image_model_train_exposure", "assigned_split"]))
    connected.link("entity", broad.evaluation_component_id.items())
    grid = None
    for year in YEARS:
        annual = indexed_plots(source_rows(f"annual/plots_{year}.parquet", f"annual/plots_{year}.json",
                               ["proposed_spatial_block"]))
        connected.link("grid", annual.proposed_spatial_block.items())
        if year == 2020:  # same reference grid as the V12 split builder
            grid = annual.proposed_spatial_block
        images = indexed_plots(source_rows(f"images/committed_{year}.parquet", f"images/committed_{year}.json",
                               ["close_image_sha256", "wide_image_sha256"]))
        for column in images:
            connected.link("image", images[column].items())
        if not set(broad.index) <= set(images.index) or not set(broad.index) <= set(annual.index):
            raise ValueError(f"Incomplete geographic/image identity join in {year}")

    table = pd.DataFrame(index=pd.Index(ids, name="plot_id"))
    table["component"] = [connected.root(pid) for pid in ids]
    table["tabular_split"] = old.tabular_split.reindex(ids)
    table["split_group"] = old.split_group.reindex(ids)
    table["original_spatial_block"] = grid.reindex(ids)
    table["evaluation_component_id"] = broad.evaluation_component_id.reindex(ids)
    table["prior_image_model_train_exposure"] = broad.prior_image_model_train_exposure.reindex(ids)
    table["proposed"] = broad.assigned_split.replace({"val": "validation"}).reindex(ids)
    table["hold_reason"] = ""
    for _, group in table.groupby("component"):
        fresh = group.index.difference(old.index)
        frozen_roles = set(group.tabular_split.dropna())
        roles = frozen_roles or set(group.proposed.dropna())
        if len(roles) != 1 or not roles <= ROLES:
            table.loc[fresh, "hold_reason"] = "Conflicting or missing geographic roles"
            continue
        role = roles.pop()
        # Apply the same component to training folds when new image/entity links
        # connect multiple historical grid groups that already had the same role.
        groups = sorted(set(group.split_group.dropna()) or set(group.original_spatial_block.dropna()))
        if not groups:
            table.loc[fresh, "hold_reason"] = "Missing reference grid"
            continue
        table.loc[group.index, "split_group"] = groups[0]
        table.loc[fresh, "tabular_split"] = role
        if role != "train":
            exposed = fresh.intersection(broad[broad.prior_image_model_train_exposure.eq(True)].index)
            table.loc[exposed, "hold_reason"] = "Previously used for image-model training"
    new = ~table.index.isin(old.index)
    table.loc[new & (table.original_spatial_block.isna() | table.evaluation_component_id.isna()), "hold_reason"] = "Missing split metadata"
    table.loc[table.index.isin(withheld), "hold_reason"] = "Withheld by frozen V12 design"
    table.loc[table.hold_reason.ne(""), "tabular_split"] = None
    table["block_group_geoid"] = switchers.group.reindex(ids)
    table["community"] = switchers.neighborhood.reindex(ids)
    history_file = workspace / "paper/replication/data/plot_histories.csv"
    histories = []
    for chunk in pd.read_csv(history_file, chunksize=50000, dtype=str):
        selected = chunk[chunk.plot_id.isin(switchers.index)].set_index("plot_id")
        histories.append(selected[[str(y) for y in YEARS]].agg("".join, axis=1))
    history = pd.concat(histories, verify_integrity=True)
    if set(history.index) != set(switchers.index) or not history.str.fullmatch(r"[RNBCAYOV]{16}").all():
        raise ValueError("Incomplete switcher model histories")
    table["model_history"] = history.reindex(ids)
    table.drop(columns=["proposed", "component"]).reset_index().to_parquet(destination / "index.parquet", index=False)
    write_json(destination / "receipt.json", {
        "index_sha256": sha(destination / "index.parquet"), "source_sha256": source_hashes,
        "split_sha256": sha(base / "SPLITS_LOCKED.json"), "histories_sha256": sha(history_file),
        "switchers_sha256": sha(switchers_file),
    })


def checked_index(workspace):
    directory = workspace / INDEX
    if not directory.exists():
        directory.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory.parent) as scratch:
            staging = Path(scratch) / "index"
            staging.mkdir()
            build_index(workspace, staging)
            try:
                staging.rename(directory)
            except OSError:
                if not directory.exists():
                    raise
    receipt = read_json(directory / "receipt.json")
    verify(workspace / "model/release/SPLITS_LOCKED.json", receipt["split_sha256"])
    verify(workspace / "sites/chicago-land/dist/assets/switchers.json", receipt["switchers_sha256"])
    verify(workspace / "paper/replication/data/plot_histories.csv", receipt["histories_sha256"])
    verify(directory / "index.parquet", receipt["index_sha256"])
    return directory / "index.parquet"


def materialize(snapshot: Path, output: Path, *, workspace: Path = ROOT) -> dict:
    """Atomically build model/ in a private release; repeating an identical input is safe."""
    snapshot, output, workspace = Path(snapshot), Path(output), Path(workspace)
    base = verify_base(workspace)
    index_path = checked_index(workspace)
    snapshot_hash = sha(snapshot)
    if output.exists():
        receipt = read_json(output / "SPLITS_LOCKED.json")
        if (receipt["snapshot_sha256"] != snapshot_hash or receipt["index_sha256"] != sha(index_path)
                or receipt["base_split_sha256"] != sha(base / "SPLITS_LOCKED.json")):
            raise ValueError("This release directory belongs to different inputs")
        for name, expected in receipt["files"].items():
            verify(output / (name + ".parquet"), expected)
        return receipt
    reviews = pd.read_csv(snapshot, dtype=str, keep_default_na=False)
    required = {"plot_id", "year", "state", "model_state", "note", "version", "published_at"}
    if not required.issubset(reviews) or reviews.empty:
        raise ValueError("Expected a published reviewer CSV with at least one explicit annotation")
    if not reviews.year.str.fullmatch(r"(201[0-9]|202[0-5])").all() or not reviews.version.str.fullmatch(r"[1-9][0-9]*").all():
        raise ValueError("Invalid review year or revision")
    reviews = reviews.astype({"year": int, "version": int})
    if reviews.duplicated(KEY).any() or not set(reviews.state) <= STATES:
        raise ValueError("Duplicate plot-year or unknown human state")
    if reviews.published_at.eq("").any() or pd.to_datetime(reviews.published_at, utc=True, errors="coerce").isna().any():
        raise ValueError("Missing or invalid publication timestamp")
    index = indexed_plots(pd.read_parquet(index_path))
    info = reviews.join(index, on="plot_id", validate="many_to_one")
    if info.model_history.isna().any() or any(r.model_state != r.model_history[r.year - 2010] for r in info.itertuples()):
        raise ValueError("Plot or model state does not match the release viewed in the atlas")
    held = info[info.hold_reason.ne("")][[*KEY, "state", "hold_reason"]]
    approved = info[info.hold_reason.eq("")].copy()
    old = pd.read_parquet(base / "split_manifest.parquet")
    if not set(approved.tabular_split) <= ROLES:
        raise ValueError("Unassigned reviewer plot in supervision")
    old["split_group"] = old.plot_id.map(index.split_group)
    fresh = approved.loc[~approved.plot_id.isin(old.plot_id)].drop_duplicates("plot_id").assign(
        cohort="switcher_reviewer", in_class390_review=False, in_conversion_review=False)
    roster = pd.concat([old, fresh[old.columns]], ignore_index=True).sort_values("plot_id")
    if roster.plot_id.duplicated().any() or roster.groupby("split_group").tabular_split.nunique().gt(1).any():
        raise ValueError("Cross-split group in resulting roster")
    old_labels = pd.read_parquet(base / "labels.parquet").drop(columns=old.columns.difference(["plot_id"]))
    additions = approved.rename(columns={"state":"site_state", "version":"revision", "published_at":"reviewed_at_utc"}).assign(
        label_view="atlas_reviewer", image_sha256_label=None, source="human_switcher_reviewer", review_queue=snapshot_hash)
    old_labels = old_labels.loc[~pd.MultiIndex.from_frame(old_labels[KEY]).isin(pd.MultiIndex.from_frame(approved[KEY]))]
    labels = pd.concat([old_labels, additions[old_labels.columns]], ignore_index=True).merge(roster, on="plot_id", validate="many_to_one")
    if labels.duplicated(KEY).any() or len(labels) != len(old_labels) + len(approved):
        raise ValueError("Duplicate or missing human supervision")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
        staging = Path(scratch) / "dataset"
        staging.mkdir()
        roster.to_parquet(staging / "split_manifest.parquet", index=False)
        labels.sort_values(KEY).to_parquet(staging / "labels.parquet", index=False)
        held.to_parquet(staging / "held_reviews.parquet", index=False)
        receipt = {
            "version":"V12 with published reviewer labels", "base_split_sha256":sha(base / "SPLITS_LOCKED.json"),
            "snapshot_sha256":snapshot_hash, "index_sha256":sha(index_path),
            "plots":roster.tabular_split.value_counts().to_dict(), "labels":labels.tabular_split.value_counts().to_dict(),
            "published_labels":approved.tabular_split.value_counts().to_dict(), "held_reviews":len(held),
            "yard_block_group":read_json(base / "SPLITS_LOCKED.json")["yard_block_group"],
            "files":{p.stem:sha(p) for p in staging.glob("*.parquet")},
        }
        write_json(staging / "SPLITS_LOCKED.json", receipt)
        staging.rename(output)
    return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare", help="Precompute the switcher geographic and image split index")
    publish = commands.add_parser("materialize", help="Build a new private label dataset from a published snapshot")
    publish.add_argument("snapshot", type=Path)
    publish.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        print(checked_index(ROOT))
    else:
        print(json.dumps(materialize(args.snapshot, args.output), indent=2))
