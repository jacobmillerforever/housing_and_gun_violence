"""Single, fail-closed data entry point for V13 training, evaluation, inference and Studio."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from context_cloud_common import atomic_json, sha
from v13_labels import build_labels, label_sources, live_label_digest, verify_label_images
from v13_population import build_population, population_sources
from v13_sources import county, images, link, read, tensors

HOME = Path("data/site-state/v13")
ROOT = Path(__file__).resolve().parents[1]
REFRESH = "Decisions changed. Run python model/v13.py refresh-labels and reopen the viewer."
VERSION = "V13"
LOCK = ROOT / "model/v13-sources.json"


def source_lock(manifest):
    """Portable hashes of immutable sources only, independent of which labels have been saved."""
    groups = {
        "registry": manifest["membership_sources"],
        "review_design": manifest["label_sources"],
        "aerials": {}, "records": {}, "predictors": {},
    }
    for name, item in manifest["files"].items():
        if name.startswith("images/"):
            group = "aerials"
        elif name.startswith(("inputs/records/", "inputs/assessor/", "inputs/zoning/", "inputs/annual/",
                              "inputs/registry/", "inputs/geography/", "inputs/cmap/", "inputs/targets/")):
            group = "records"
        elif name in {"inputs/physical_assessor.duckdb", "inputs/encoder.pt", "inputs/panel_sources.json",
                      "inputs/reference_footprints.parquet", "inputs/tensors.json", "inputs/input_schema.json"}:
            group = "predictors"
        else:
            continue
        groups[group][name] = item["sha256"]
    def checksum(group):
        return hashlib.sha256(json.dumps(group, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return dict(version=VERSION, population=manifest["population"], rubric_sha256=manifest["labels"]["rubric_sha256"],
                source_sha256={name: checksum(items) for name, items in groups.items()})


def _capture(directory, subdirs):
    files = {}
    for name in subdirs:
        for path in sorted((directory / name).rglob("*")):
            if not path.is_file() or (directory / "images/cache") in path.parents:
                continue
            before = path.stat()
            digest = sha(path)
            if before.st_mtime_ns != path.stat().st_mtime_ns:
                raise ValueError(f"Changed during verification: {path}")
            files[path.relative_to(directory).as_posix()] = {
                "bytes": before.st_size, "mtime_ns": before.st_mtime_ns, "sha256": digest}
    return files


def _sources(root, files):
    # SQLite transactions are pinned logically. A WAL checkpoint is not a label change.
    return {p.relative_to(root).as_posix(): sha(p) for p in files if p.suffix != ".sqlite3"}


def _validate_summary(stats):
    if source_lock(stats) != read(LOCK):
        raise ValueError("Data sources differ from model/v13-sources.json. Review the edition before using it.")
    pop = stats["population"]
    if (pop["plots"], pop["paper_plots"], pop["additional_plots"]) != (498836, 488506, 10330):
        raise ValueError("Unexpected membership for this edition")
    if (any(stats["panel"][k] != pop[k] for k in ("plots", "paper_plots", "plot_years"))
            or stats["images"]["indexed_pairs"] != pop["plot_years"]
            or stats["tensors"]["parts"] != 128 or stats["search"]["plots"] != pop["plots"]):
        raise ValueError("Roster, viewer, images or predictor coverage disagree")
    if stats["labels"]["rows"] != sum(stats["label_images"][k] for k in ("verified_rows", "atlas_without_hash")):
        raise ValueError("Unaccounted review records")


def _search_summary(dest):
    import duckdb
    with duckdb.connect(config={"threads": 2, "memory_limit": "450MB"}) as db:
        db.read_parquet(str(dest / "inputs/search.parquet")).create_view("search")
        db.read_parquet(str(dest / "inputs/plots.parquet")).create_view("roster")
        n, unique, bad, blank = db.sql("""
            SELECT count(*), count(DISTINCT s.plot_id), count(*) FILTER (
                r.plot_id IS NULL OR s.in_paper IS DISTINCT FROM r.in_paper OR
                array_to_string(r.member_pins, ' | ') IS DISTINCT FROM s.member_pins),
                count(*) FILTER (s.address='')
            FROM search s FULL JOIN roster r USING(plot_id)
        """).fetchone()
        if bad or n != unique:
            raise ValueError("Search omits, duplicates or misidentifies eligible plots")
        return dict(plots=n, no_address=blank)


def _publish(root, manifest):
    dest = root / HOME
    _validate_summary(manifest)
    if manifest["labels"]["live_sha256"] != live_label_digest(root):
        raise ValueError("Review changed while building. Refresh the labels before publishing.")
    manifest["created_utc"] = datetime.now(timezone.utc).isoformat()
    atomic_json(dest / "manifest.json", manifest)
    atomic_json(dest.parent / "CURRENT.json", {
        "version": VERSION, "directory": HOME.as_posix(), "manifest_sha256": sha(dest / "manifest.json")})


def seal(root, stats):
    dest = root / HOME
    if (dest / "manifest.json").exists() or (dest.parent / "CURRENT.json").exists():
        raise FileExistsError("Current release already exists")
    stats["search"] = _search_summary(dest)
    stats["label_images"] = verify_label_images(dest)
    stats.update(version=VERSION, years=list(range(2010, 2026)),
                 membership_sources=_sources(root, population_sources(root)),
                 label_sources=_sources(root, label_sources(root)),
                 files=_capture(dest, ("inputs", "labels", "images")))
    _publish(root, stats)


def build(root):
    """Bootstrap once from the fixed source family. Never overwrite a working edition."""
    from v13_panel import build_panel
    from v13_viewer import prepare_search

    dest = root / HOME
    if (dest.parent / "CURRENT.json").exists():
        raise FileExistsError("For new decisions use refresh-labels. Inputs require a new edition.")
    dest.mkdir(parents=True, exist_ok=False)
    stats = {"population": build_population(root, dest), "labels": build_labels(root, dest)}
    stats["county"] = county(root, dest / "inputs")
    prepare_search(dest)
    stats["tensors"] = tensors(root, dest / "inputs")
    stats["images"] = images(root, dest, stats["population"]["plots"])
    stats["panel"] = build_panel(root, dest)
    seal(root, stats)


def _load(root, *, deep=False, live=True):
    dest = root / HOME
    pointer = read(dest.parent / "CURRENT.json")
    if (pointer.get("version") != VERSION or pointer.get("directory") != HOME.as_posix()
            or pointer.get("manifest_sha256") != sha(dest / "manifest.json")):
        raise ValueError("Missing or mismatched V13 release pointer")
    manifest = read(dest / "manifest.json")
    if manifest["version"] != VERSION or manifest["years"] != list(range(2010, 2026)):
        raise ValueError("Wrong model edition or time window")
    _validate_summary(manifest)
    # Small metadata checks at launch, full SHA-256 verification before model work.
    for name, expected in manifest["files"].items():
        path = dest / name
        stat = path.stat()
        if (stat.st_size != expected["bytes"] or
                (deep or stat.st_mtime_ns != expected["mtime_ns"]) and sha(path) != expected["sha256"]):
            raise ValueError(f"Changed V13 file: {name}")
    if _sources(root, label_sources(root)) != manifest["label_sources"]:
        raise ValueError("Reviewer design, queue or rubric changed. Audit the new pass before importing it.")
    if live and live_label_digest(root) != manifest["labels"]["live_sha256"]:
        raise ValueError(REFRESH)
    return manifest


def current_release(workspace=ROOT, *, deep=False):
    root = Path(workspace).resolve()
    _load(root, deep=deep)
    return root / HOME


def refresh_labels(root):
    """Replace the snapshot only after validation, preserving its predecessor and any score pointer."""
    dest = root / HOME
    previous = _load(root, live=False)
    if previous["labels"]["live_sha256"] == live_label_digest(root):
        return
    backup = root / "archive/retired-site-state/label-editions" / sha(dest / "manifest.json")
    with TemporaryDirectory(dir=dest.parent) as temp:
        stage = Path(temp)
        link(dest / "inputs/plots.parquet", stage / "inputs/plots.parquet")
        for year in previous["years"]:
            f = f"images/committed_{year}.parquet"
            link(dest / f, stage / f)
        summary = build_labels(root, stage)
        label_images = verify_label_images(stage)
        files = _capture(stage, ["labels"])
        # New groups need an explicit split and corresponding predictors.
        key = "labels/splits.parquet"
        if previous["files"][key]["sha256"] != files[key]["sha256"]:
            import pandas as pd
            pd.testing.assert_frame_equal(pd.read_parquet(dest / key), pd.read_parquet(stage / key))
        updated = dict(previous, labels=summary, label_images=label_images, files={**previous["files"], **files})
        _validate_summary(updated)
        backup.mkdir(parents=True, exist_ok=False)
        import shutil
        shutil.copyfile(dest / "manifest.json", backup / "manifest.json")
        shutil.copyfile(dest.parent / "CURRENT.json", backup / "CURRENT.json")
        (dest / "labels").rename(backup / "labels")
        try:
            if (dest / "scores.json").exists():
                (dest / "scores.json").rename(backup / "scores.json")
            (stage / "labels").rename(dest / "labels")
            _publish(root, updated)
        except BaseException:
            if (dest / "labels").exists():
                (dest / "labels").rename(stage / "labels")
            (backup / "labels").rename(dest / "labels")
            if (backup / "scores.json").exists():
                (backup / "scores.json").rename(dest / "scores.json")
            (backup / "manifest.json").replace(dest / "manifest.json")
            (backup / "CURRENT.json").replace(dest.parent / "CURRENT.json")
            backup.rmdir()
            raise


def current_scores(workspace, release):
    """Only a complete score file tied to this exact V13 snapshot can reach Studio."""
    file = release / "scores.json"
    if not file.exists():
        return None
    receipt = read(file)
    path = (Path(workspace) / receipt["path"]).resolve()
    if (receipt.get("version") != VERSION or not path.is_relative_to((Path(workspace) / "runs/v13").resolve())
            or receipt["manifest_sha256"] != sha(release / "manifest.json")
            or receipt["sha256"] != sha(path)):
        raise ValueError("Scores do not belong to the current V13 snapshot")
    import duckdb
    with duckdb.connect(config={"threads": 2, "memory_limit": "700MB"}) as db:
        db.read_parquet(str(release / "inputs/plots.parquet")).create_view("roster")
        db.read_parquet(str(path)).create_view("scores")
        if db.sql("""
            WITH histories AS (
                SELECT plot_id FROM scores GROUP BY plot_id HAVING count(*)=16 AND
                count(DISTINCT year)=16 AND count(*) FILTER (year BETWEEN 2010 AND 2025
                AND year=trunc(year) AND predicted_state IN ('R','N','B','C','A','Y','O','V'))=16
            )
            SELECT 1 FROM histories FULL JOIN roster USING(plot_id)
            WHERE histories.plot_id IS NULL OR roster.plot_id IS NULL LIMIT 1
        """).fetchone() or db.sql("SELECT count(*) FROM scores").fetchone()[0] != 7981376:
            raise ValueError("Incomplete V13 scores or wrong population")
    return path


class ModelData:
    """Read a single verified snapshot for a future worker. Does not fit or score a model."""

    def __init__(self, workspace=ROOT):
        self.release = current_release(workspace, deep=True)
        self.identity = sha(self.release / "manifest.json")
        self.inputs = self.release / "inputs"
        self.schema = read(self.inputs / "input_schema.json")
        self.tensors = read(self.inputs / "tensors.json")

    def supervised(self, role):
        """Full histories for the selected role, with only eligible annual targets attached."""
        import pandas as pd
        if role not in {"train", "validation", "test"}:
            raise ValueError("Choose train, validation or test")
        folder = self.release / "labels"
        mask = [("tabular_split", "=", role), ("supervised", "=", True)]
        labels = pd.read_parquet(folder / "labels.parquet", columns=["plot_id", "year", "site_state"], filters=mask)
        splits = pd.read_parquet(folder / "splits.parquet", filters=[("tabular_split", "=", role)])
        frame = pd.read_parquet(self.inputs / "reviewed.parquet",
                                filters=[("plot_id", "in", labels.plot_id.unique().tolist())])
        frame = frame.merge(splits, on="plot_id", validate="many_to_one")
        frame = frame.merge(labels, on=["plot_id", "year"], how="left", validate="one_to_one")
        if (len(frame) != 16 * labels.plot_id.nunique() or frame.site_state.count() != len(labels)
                or self.identity != sha(self.release / "manifest.json")):
            raise ValueError("Training inputs no longer align with reviewed decisions")
        return frame.sort_values(["plot_id", "year"]).reset_index(drop=True)

    def inference_parts(self):
        """Yield every eligible plot once, independent of the availability of supervision."""
        for i, tensor in enumerate(self.tensors["tensor_parts"]):
            if self.identity != sha(self.release / "manifest.json"):
                raise ValueError("Release changed during inference")
            yield i, self.inputs / f"tabular/part_{i:03}.parquet", tensor
