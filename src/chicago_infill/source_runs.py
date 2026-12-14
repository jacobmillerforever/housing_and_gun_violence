"""Read explicitly selected acquisition receipts and propose updates for review."""
import argparse
import hashlib
import json
from pathlib import Path
import re

from .metadata import atomic_json

LOCK = Path("config/source-runs.json")
PROPOSAL = Path("metadata/proposed-source-runs.json")


def _read(path, expected):
    raw = path.read_bytes()
    checksum = hashlib.sha256(raw).hexdigest()
    if expected is not None and checksum != expected:
        raise ValueError(f"Acquisition receipt changed at {path}")
    return json.loads(raw), checksum


def _manifest(root, name, run, expected):
    if not re.fullmatch(r"[a-zA-Z0-9_]+", name) or not re.fullmatch(r"[a-zA-Z0-9_-]+", run):
        raise ValueError("Invalid source or run identifier")
    path = root / "metadata/manifests" / name / f"{run}.json"
    m, checksum = _read(path, expected)
    if (m["source"] != name or m["run"] != run or m["status"] != "complete_for_scope"
            or m.get("scope", {}).get("smoke") or m["raw_dir"] != f"data/raw/{name}/{run}"):
        raise ValueError(f"Expected a complete production retrieval for {name} in {run}")
    records = [f for f in m.get("files", []) if f["path"].endswith(".parquet")]
    records.extend(page["parquet"] for part in m.get("partitions", {}).values()
                   for page in part.get("pages", []))
    base = (root / "data/interim" / name / run).resolve()
    for f in records:
        file = root / f["path"]
        if not file.resolve().is_relative_to(base) or not file.is_file() or file.stat().st_size != f["bytes"]:
            raise ValueError(f"Missing, altered or out-of-run Parquet file for {name} at {file}")
    return m, {"run": run, "sha256": checksum}


def _crime(root, manifests, expected):
    local = {k: m["run"] for k, m in manifests.items() if m.get("scope", {}).get("local_import")}
    if not local:
        return None, None
    if len(set(local.values())) != 1:
        raise ValueError("Select all local crime sources from one import")
    run = next(iter(local.values()))
    receipt, checksum = _read(root / "metadata/crime/runs" / f"{run}.json", expected)
    paths = {name: f"metadata/manifests/{name}/{run}.json" for name in local}
    if (receipt["run"] != run or receipt["status"] != "complete_for_supplied_files"
            or {k: s["manifest"] for k, s in receipt["sources"].items()} != paths):
        raise ValueError("Crime derivatives do not match the selected local sources")
    return receipt, {"run": run, "sha256": checksum}


def active_runs(root):
    """Production consumers have no discovery or chronological fallback."""
    path = root / LOCK
    if not path.is_file():
        raise ValueError(f"Select acquisition runs in {path} before inspecting data")
    lock = json.loads(path.read_bytes())
    if lock["version"] != 1 or not lock["sources"]:
        raise ValueError(f"Unsupported or empty acquisition lock at {path}")
    selected = {}
    for name, item in lock["sources"].items():
        selected[name], actual = _manifest(root, name, item["run"], item["sha256"])
        if item != actual:
            raise ValueError(f"Incorrect acquisition lock for {name}")
    crime, actual = _crime(root, selected, (lock.get("crime") or {}).get("sha256"))
    if actual != lock.get("crime"):
        raise ValueError("Crime receipt differs from the selected acquisition edition")
    return selected, crime


def propose(root, choices):
    """Carry forward unchanged pins verbatim. Only user-selected runs receive new hashes."""
    lock = root / LOCK
    prior = json.loads(lock.read_bytes()) if lock.exists() else {"version": 1, "sources": {}}
    if prior["version"] != 1:
        raise ValueError("Unsupported acquisition lock")
    changes = {}
    for choice in choices:
        name, _, run = choice.partition("=")
        if not run or name in changes:
            raise ValueError(f"Specify each selection once as SOURCE=RUN, received {choice}")
        changes[name] = run
    selected, pins = {}, {}
    for name in sorted(prior["sources"].keys() | changes.keys()):
        old = prior["sources"].get(name, {})
        run = changes.get(name, old.get("run"))
        selected[name], pins[name] = _manifest(root, name, run, None if name in changes else old["sha256"])
    replacing_crime = any(selected[k].get("scope", {}).get("local_import") for k in changes)
    expected = None if replacing_crime else (prior.get("crime") or {}).get("sha256")
    _, crime = _crime(root, selected, expected)
    atomic_json(root / PROPOSAL, {"version": 1, "sources": pins, "crime": crime})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--select", action="append", required=True, metavar="SOURCE=RUN")
    args = parser.parse_args()
    propose(args.root.resolve(), args.select)
    print(f"Review {args.root / PROPOSAL} before replacing {args.root / LOCK}.")
