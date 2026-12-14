"""Connection-local views for a restored workspace. Never run stored SQL or rewrite a catalog."""
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re


COUNTY = {"addresses", "universe", "values", "characteristics", "assessor_permits", "city_permits"}
REVIEW = Path("data/interim/research/plot_year_review_v1/catalog.duckdb")


def _views(db):
    return dict(db.execute("""
        SELECT view_name, sql FROM duckdb_views()
        WHERE NOT internal AND NOT temporary AND schema_name='main' AND database_name=current_database()
    """).fetchall())


def _feed(folder):
    return re.sub(r"_geo_supplement_\d+$", "", folder)


def bind_views(db, root, groups):
    """Shadow the unqualified names used by the readers on this read-only connection."""
    for name, paths in groups.items():
        if not re.fullmatch("[a-z_]+", name) or not paths or len(set(paths)) != len(paths):
            raise ValueError(f"Unexpected or incomplete source list for {name}")
        literals = []
        for relative in paths:
            path = root / relative
            if (relative.is_absolute() or ".." in relative.parts or path.suffix != ".parquet"
                    or any(c in str(path) for c in "*?[]") or not path.is_relative_to(root)
                    or path.resolve(strict=True) != path or not path.is_file()):
                raise ValueError(f"Invalid restored path: {relative}")
            literals.append("'" + path.as_posix().replace("'", "''") + "'")
        db.execute(f'''CREATE TEMP VIEW "{name}" AS SELECT * FROM read_parquet(
            [{",".join(literals)}], union_by_name=true, hive_partitioning=false)''')


def bind_v13(db, release, *, physical=False):
    """The verified release lists the records. DuckDB's Python-created views have no SQL text."""
    names = set(_views(db))
    if not names:  # A catalog made entirely of native tables has no external dependencies.
        return
    manifest = json.loads((release / "manifest.json").read_bytes())
    files = manifest["files"]
    if physical:
        if names != {"links", "coverage", "dictionary", "footprints"}:
            raise ValueError("Unexpected physical assessor views")
        sources = json.loads(db.execute("SELECT manifest FROM release").fetchone()[0])["inputs"]
        groups = {}
        for name in names:
            folder = Path("inputs" if name == "footprints" else "inputs/assessor")
            relative = folder / PureWindowsPath(sources[name]["path"]).name
            if files[relative.as_posix()]["sha256"] != sources[name]["sha256"]:
                raise ValueError(f"Assessor source differs from V13: {name}")
            groups[name] = [relative]
    else:
        if names != COUNTY or set(manifest["county"]) != COUNTY:
            raise ValueError("Unexpected V13 record feeds")
        groups = {name: [] for name in COUNTY}
        for key in files:
            if key.startswith("inputs/records/"):
                relative = Path(key)
                name = _feed(relative.parts[2])
                if name not in groups:
                    raise ValueError(f"Unexpected V13 record: {key}")
                groups[name].append(relative)
        if {name: len(paths) for name, paths in groups.items()} != manifest["county"]:
            raise ValueError("Incomplete V13 record feeds")
    bind_views(db, release, groups)


def review_paths(db, catalog, metadata):
    """Only the original review catalog embeds SQL and has a recorded workspace root."""
    if catalog.parts[-len(REVIEW.parts):] != REVIEW.parts:
        return {}
    root = catalog.parents[len(REVIEW.parts) - 1]
    old = metadata["source_root"]
    if Path(old) == root:
        return {}
    origin = PureWindowsPath(old) if PureWindowsPath(old).is_absolute() else PurePosixPath(old)
    if not origin.is_absolute() or type(origin)(metadata["catalog"]) != origin / REVIEW.as_posix():
        raise ValueError("The original review root does not match its catalog")
    views = _views(db)
    expected = COUNTY | {"city_land", "exempt", "annual"}
    if metadata["cclba_available"]:
        expected.add("cclba")
    if set(views) != expected:
        raise ValueError("Unexpected original review views")
    groups = {}
    for name, sql in views.items():
        paths = []
        for item in re.findall(r"'((?:[^']|'')*)'", sql):
            if not item.endswith(".parquet"):
                continue
            original = type(origin)(item.replace("''", "'"))
            relative = Path(*original.relative_to(origin).parts)
            if name == "annual":
                valid = relative.parent == Path("output/residential-plots-v1/manifests")
            elif name == "cclba":
                valid = relative == Path("data/interim/research/vacancy_audit/cclba_transactions.parquet")
            else:
                valid = relative.parts[:2] == ("data", "interim") and _feed(relative.parts[2]) == name
            if not valid:
                raise ValueError(f"Unexpected original review source for {name}")
            paths.append(relative)
        if not paths or len(paths) != sql.count(".parquet"):
            raise ValueError(f"Unrecognized original review view: {name}")
        groups[name] = paths
    metadata.update(source_root=str(root), catalog=str(catalog))
    return groups
