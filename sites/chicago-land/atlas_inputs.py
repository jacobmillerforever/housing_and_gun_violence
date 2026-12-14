"""Resolve the published atlas edition only. Run directly for a read-only check."""
from functools import cache
import hashlib
import json
from pathlib import Path


SITE = Path(__file__).resolve().parent
ROOT = SITE.parents[1]
EDITION = "citywide-2010-2025-v1"


@cache
def inventory():
    lock = json.loads((SITE / "atlas-inputs.json").read_bytes())
    if lock["edition"] != EDITION:
        raise ValueError("The input lock belongs to a different atlas edition")
    return lock["inputs"]


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@cache
def files(name):
    """One checksum covers the listed relative paths and file hashes in order."""
    if name == "tabular":
        tables = json.loads((ROOT / "model/release/tables.json").read_bytes())
        paths = []
        for relative, expected in tables.items():
            if relative.startswith("tabular/"):
                path = ROOT / "data/interim/research/homework_v10_full" / relative
                if digest(path) != expected:
                    raise ValueError(f"V12 table changed: {relative}")
                paths.append(str(path))
        if not paths:
            raise ValueError("No V12 administrative tables")
        return paths
    spec = inventory()[name]
    names = spec.get("files")
    if names is None:
        names = [spec["pattern"].format(i) for i in range(spec["start"], spec["stop"])]
    if not names or len(names) != len(set(names)):
        raise ValueError(f"Missing or duplicate inputs for {name}")
    check = hashlib.sha256()
    paths = []
    for filename in names:
        relative = Path(spec["folder"]) / filename
        path = ROOT / relative
        if not path.resolve().is_relative_to(ROOT):
            raise ValueError(f"Atlas input outside the workspace: {path}")
        check.update(f"{relative.as_posix()} {digest(path)}\n".encode())
        paths.append(str(path))
    if check.hexdigest() != spec["sha256"]:
        raise ValueError(f"Changed {EDITION} inputs for {name}. Restore the pinned files or prepare a new edition.")
    return paths


def file(name):
    path, = files(name)
    return Path(path)


def sql_list(name):
    """A DuckDB list literal for generated evidence queries."""
    return "[" + ",".join("'" + Path(p).as_posix().replace("'", "''") + "'" for p in files(name)) + "]"


if __name__ == "__main__":
    for group in [*inventory(), "tabular"]:
        print(f"{EDITION}  {group}  {len(files(group))} verified")
