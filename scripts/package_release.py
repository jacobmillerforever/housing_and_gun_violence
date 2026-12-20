"""Build the standalone paper packet, public repository, or model companion archives."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import subprocess
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
FILE_LIST = "config/publication-files.txt"
MODEL = ROOT / "model/release"


def safe_name(value):
    name = PurePosixPath(value)
    if (not name.parts or name.is_absolute() or ".." in name.parts or ":" in value
            or "\\" in value or str(name) != value):
        raise ValueError(f"Expected a relative POSIX file name: {value!r}")
    return value


def public_files():
    """Repack an extracted website download using its generated inventory."""
    packet = json.loads((ROOT / "paper/release.json").read_bytes())["files"]
    frozen = {f"paper/replication/{key}": value for key, value in packet.items()}
    listed = [safe_name(line) for line in (ROOT / FILE_LIST).read_text(encoding="utf-8").splitlines()
              if line and not line.startswith("#")]
    missing = set(frozen).difference(listed)
    if missing:
        raise ValueError(f"Public file list omits paper inputs: {sorted(missing)}")
    if len(listed) != len(set(listed)):
        raise ValueError(f"Repeated entries in {FILE_LIST}")
    return [(name, ROOT / name, frozen.get(name)) for name in sorted(listed)]


def build_paper(output, edition="v13"):
    if edition == "v13":
        packet = ROOT / "paper/v13"
        receipt = packet / "SHA256SUMS"
        manifest = {}
        for line in receipt.read_text(encoding="utf-8").splitlines():
            checksum, name = line.split("  ", 1)
            if name in manifest or name == receipt.name:
                raise ValueError(f"Duplicate release path: {name}")
            manifest[safe_name(name)] = checksum
        if not {"Paper.pdf", "Replication.ipynb", "reproduce.py", "data/panel.csv.gz"} <= manifest.keys():
            raise ValueError("Incomplete V13 manifest")
        manifest[receipt.name] = hashlib.sha256(receipt.read_bytes()).hexdigest()
        files = [(f"Chicago housing replication V13/{name}", packet / name, checksum)
                 for name, checksum in sorted(manifest.items())]
        return build(files, output, packet)
    if edition != "v12":
        raise ValueError(f"Unknown edition: {edition}")
    packet = ROOT / "paper/replication"
    manifest = json.loads((ROOT / "paper/release.json").read_bytes())["files"]
    files = [(f"Chicago housing replication/{safe_name(name)}", packet / name, checksum)
             for name, checksum in sorted(manifest.items())]
    build(files, output, packet)


def build_public(output, ref=None):
    if not (ROOT / ".git").exists():
        if ref or not (ROOT / FILE_LIST).is_file():
            raise ValueError("Use a Git checkout for a named revision, or repack an extracted publication ZIP.")
        return build(public_files(), output, ROOT)

    output = output.resolve()
    if output.suffix.lower() != ".zip":
        raise ValueError("The output must have a .zip extension")
    git = ["git", "-C", str(ROOT)]
    commit = subprocess.check_output(
        [*git, "rev-parse", "--verify", "--end-of-options", (ref or "HEAD") + "^{commit}"], text=True,
    ).strip()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        subprocess.run([*git, "archive", "--format=zip", "-o", str(temporary), commit], check=True)
        with ZipFile(temporary, "a") as archive:
            release = json.loads(archive.read("paper/release.json"))
            for name, expected in release["files"].items():
                with archive.open("paper/replication/" + safe_name(name)) as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                        raise ValueError(f"Frozen paper input differs at {commit}: {name}")
            files = [i.filename for i in archive.infolist() if not i.is_dir()]
            if FILE_LIST not in files:
                inventory = f"# Source commit {commit}\n" + "\n".join(sorted([*files, FILE_LIST])) + "\n"
                archive.writestr(ZipInfo(FILE_LIST), inventory, compress_type=ZIP_DEFLATED)
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"{output} ({commit[:12]}, {output.stat().st_size / 2**20:.1f} MiB)")


def companion_files(workspace):
    research = workspace / "data/interim/research"
    paths = {
        "cohort.parquet": research / "homework_cmap2010_v1/cohort.parquet",
        "legacy_features.parquet": research / "site_state_reversal_v10/model_inputs.parquet",
    }
    tables = json.loads((MODEL / "tables.json").read_bytes())
    files = []
    for name, checksum in sorted(tables.items()):
        safe_name(name)
        if name in paths:
            source = paths[name]
        elif name.startswith("tabular/"):
            source = research / "homework_v10_full" / name
        else:
            raise ValueError(f"Unknown companion input {name}")
        files.append((name, source, checksum))
    released = json.loads((MODEL / "inputs.json").read_bytes())
    encoder = released["encoder"]
    probes = research / "cmap_training_sample_v1/temporal_training/cmap-temporal-l4-20261029/inference_probes"
    files.append(("encoder.pt", probes / (encoder["sha256"] + "_model.pt"), encoder["sha256"]))
    imagery = research / "cmap_training_sample_v1"
    files.extend([
        ("imagery/manifest.json", imagery / "cloud_release/manifest.json", None),
        ("imagery/source_tiles.parquet", imagery / "images/source_tiles.parquet", None),
    ])
    original = json.loads((research / "site_state_v7_full_panel_v1/full_inputs.json").read_bytes())
    if original["panel_identity"] != released["panel_identity"]:
        raise ValueError("Archive refers to a different source panel")
    for published, archived in zip([encoder, *released["tensor_parts"]],
                                   [original["encoder"], *original["tensor_parts"]], strict=True):
        if any(published[k] != archived[k] for k in ("bytes", "sha256")):
            raise ValueError(f"Source archive differs from the release: {published['path']}")
        published["uri"] = archived["uri"]
        if "generation" in archived:
            published["generation"] = archived["generation"]
    pointers = (json.dumps(released, indent=2) + "\n").encode("utf-8")
    return files, {"archive-inputs.json": pointers}


def image_index_files(workspace, year):
    """Annual crop geometry and image identities for readers starting from tiles."""
    source = workspace / "data/interim/research/cmap_training_sample_v1"
    receipt = json.loads((source / f"images/committed_{year}.json").read_bytes())
    if int(receipt["year"]) != year:
        raise ValueError("The archived image receipt identifies a different year")
    return [
        (f"annual/plots_{year}.parquet", source / f"annual/plots_{year}.parquet", None),
        (f"images/committed_{year}.parquet", source / f"images/committed_{year}.parquet", receipt["sha256"]),
    ]


def add_file(archive, name, source, expected):
    info = ZipInfo(name)
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    info.compress_type = ZIP_DEFLATED
    checksum = hashlib.sha256()
    with source.open("rb") as reader, archive.open(info, "w", force_zip64=True) as writer:
        while block := reader.read(1024 * 1024):
            checksum.update(block)
            writer.write(block)
    if expected and checksum.hexdigest() != expected:
        raise ValueError(f"Frozen input differs from its release receipt: {name}")


def build(files, output, source_root, generated=None):
    output = output.resolve()
    if output.suffix.lower() != ".zip":
        raise ValueError("The output must have a .zip extension")
    for name, path, _ in files:
        if not path.is_file():
            raise FileNotFoundError(f"Missing release input {name}: {path}")
        if not path.resolve().is_relative_to(source_root):
            raise ValueError(f"Release file resolves outside source workspace: {name}")
        if path.resolve() == output:
            raise ValueError(f"Output collides with input {name}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        with ZipFile(temporary, "w") as archive:
            for name, path, checksum in files:
                add_file(archive, name, path, checksum)
            for name, content in (generated or {}).items():
                archive.writestr(ZipInfo(name), content, compress_type=ZIP_DEFLATED)
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    count = len(files) + len(generated or {})
    print(f"{output} ({count:,} files, {output.stat().st_size / 2**20:.1f} MiB)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="kind", required=True)
    paper = sub.add_parser("paper", help="standalone manuscript and verified offline replication notebook")
    paper.add_argument("--edition", choices=("v13", "v12"), default="v13")
    paper.add_argument("--output", type=Path)
    public = sub.add_parser("public", help="paper, replication data, model and viewer source")
    public.add_argument("--ref", help="Git commit or tag; defaults to HEAD")
    public.add_argument("--output", type=Path, default=ROOT / "dist/chicago-construction-2010-2025.zip")
    model = sub.add_parser("model-inputs", help="V12 cohort, administrative features and frozen encoder")
    model.add_argument("--workspace", type=Path, default=ROOT, help="original prepared research workspace")
    model.add_argument("--output", type=Path, default=ROOT / "dist/v12-model-inputs.zip")
    indexes = sub.add_parser("image-index", help="one year's full crop footprints and image index, for sharing without a Google login")
    indexes.add_argument("--workspace", type=Path, default=ROOT, help="original prepared research workspace")
    indexes.add_argument("--year", type=int, required=True)
    indexes.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.kind == "paper":
        default = "dist/v13-replication.zip" if args.edition == "v13" else "output/Chicago housing replication.zip"
        build_paper(args.output or ROOT / default, args.edition)
    elif args.kind == "public":
        build_public(args.output, args.ref)
    elif args.kind == "model-inputs":
        workspace = args.workspace.resolve()
        files, pointers = companion_files(workspace)
        build(files, args.output, workspace, pointers)
    else:
        workspace = args.workspace.resolve()
        output = args.output or ROOT / f"dist/parcel-image-index-{args.year}.zip"
        build(image_index_files(workspace, args.year), output, workspace)


if __name__ == "__main__":
    main()
