"""Verify the published replication packet and replay its notebook offline."""

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


PAPER = Path(__file__).resolve().parent
PACKET = PAPER / "replication"


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def plot_ids(path):
    """Read one unique plot ID per row, including plots without a block group."""
    ids = set()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream)
        header = next(reader, [])
        if header.count("plot_id") != 1:
            raise ValueError(f"Missing or ambiguous plot_id column in {path}")
        index = header.index("plot_id")
        for row in reader:
            if len(row) != len(header) or not row[index] or row[index] in ids:
                raise ValueError(f"Missing, duplicate or malformed plot row in {path} at line {reader.line_num}")
            ids.add(row[index])
    if not ids:
        raise ValueError(f"No plots in {path}")
    return ids


def paper_roster():
    """Only the published geography defines the fixed CMAP 2010 population."""
    name = "data/plot_geography.csv"
    release = json.loads((PAPER / "release.json").read_bytes())
    if digest(PACKET / name) != release["files"][name]:
        raise ValueError("The CMAP 2010 geography differs from the published release.")
    return plot_ids(PACKET / name)


def require_paper_roster(actual, expected, source):
    if actual != expected:
        raise ValueError(f"{source} must contain the exact CMAP 2010 paper roster. "
                         f"Missing {len(expected - actual)} plots, extra {len(actual - expected)} plots.")


def verify_packet():
    release = json.loads((PAPER / "release.json").read_text(encoding="utf-8"))
    errors = []
    for name, expected in release["files"].items():
        path = PACKET / name
        if not path.is_file():
            errors.append(f"Missing {name}")
        elif digest(path) != expected:
            errors.append(f"Changed {name}")
    if errors:
        raise ValueError("Release verification failed\n" + "\n".join(errors))
    print(f"Verified {len(release['files'])} files for {release['name']}.")
    return release


def replay(output, release, data_dir=None, histories=None):
    if output.resolve().is_relative_to(PACKET):
        raise ValueError("Choose an output path outside the frozen replication folder.")
    data_dir = (data_dir or PACKET / "data").resolve()
    histories = (histories or data_dir / "plot_histories.csv").resolve()
    with histories.open(encoding="utf-8-sig", newline="") as source:
        columns = next(csv.reader(source), [])
    years = range(release["first_year"], release["last_year"] + 1)
    if columns != ["plot_id", *map(str, years)]:
        raise ValueError("The published notebook expects 2010–2025. Use update.py estimate for another window.")
    # Two alternative files can agree with each other and still include later entrants.
    roster = paper_roster()
    geography = data_dir / "plot_geography.csv"
    if geography != PACKET / "data/plot_geography.csv":
        require_paper_roster(plot_ids(geography), roster, geography)
    require_paper_roster(plot_ids(histories), roster, histories)
    del roster
    import nbformat
    from nbclient import NotebookClient

    selected = {}
    for name, expected in release["files"].items():
        if name.startswith("data/"):
            source = histories if name == "data/plot_histories.csv" else data_dir / name[5:]
            selected[name] = expected if source == PACKET / name else digest(source)
    changed = [name for name, actual in selected.items() if actual != release["files"][name]]
    output.parent.mkdir(parents=True, exist_ok=True)
    notebook = nbformat.read(PACKET / "Replication.ipynb", as_version=4)
    # Save paths relative to the executed notebook so it can also be opened and rerun.
    def input_path(path):
        try:
            return Path(os.path.relpath(path, output.parent.resolve())).as_posix()
        except ValueError:  # On Windows the input can live on a different drive.
            return path.as_posix()

    for cell in notebook.cells:
        if cell.cell_type == "code":
            cell.source = cell.source.replace(
                "from citywide import",
                f"import sys\nsys.path.insert(0, {input_path(PACKET)!r})\nfrom citywide import",
            )
            cell.source = cell.source.replace('data = Path("data")', f"data = Path({input_path(data_dir)!r})")
            cell.source = cell.source.replace('data / "plot_histories.csv"', f"Path({input_path(histories)!r})")
    notebook.metadata["replication"] = dict(input_sha256=selected, differences_from_release=changed)
    if changed:
        summary = (f"{len(changed)} of {len(selected)} input files differ from the published packet. "
                   "All other inputs retain their published contents, including any unchanged "
                   "validation, ownership, and first-construction parcel supplements.")
        print(summary)
        notebook.cells.insert(1, nbformat.v4.new_markdown_cell(
            "**Alternative input run.** " + summary + "\n\nChanged files\n\n" +
            "\n".join("- `" + name + "`" for name in changed)))
    client = NotebookClient(notebook, kernel_name="python3", timeout=None)
    client.execute(cwd=str(output.parent.resolve()))
    messages = [
        output["text"] for cell in notebook.cells for output in cell.get("outputs", [])
        if output.output_type == "stream"
    ]
    if changed:
        print("Published comparison:", " ".join(release["notebook_checks"]))
        for message in messages:
            if ("shootings per treated group-year." in message
                    or message.startswith(("95% CI [", "Within-quartile pooled estimate ", "Recent lower minus upper "))):
                print(message.strip())
    else:
        for expected in release["notebook_checks"]:
            if not any(expected in message for message in messages):
                raise ValueError(f"Notebook results differ from the published result: {expected}")
            print(expected)
    with NamedTemporaryFile(dir=output.parent, delete=False) as temp:
        staging = Path(temp.name)
    try:
        nbformat.write(notebook, staging)
        staging.replace(output)
    finally:
        staging.unlink(missing_ok=True)
    print(f"Executed notebook written to {output}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="verify the original release files with SHA-256")
    run = commands.add_parser("run", help="execute all notebook cells and check the citywide, quartile, and value-half results")
    run.add_argument("--output", type=Path, default=PAPER / "build" / "Replication.ipynb")
    run.add_argument("--data-dir", type=Path, help="complete 2010–2025 data directory with revised supplements")
    run.add_argument("--histories", type=Path, help="use this 2010–2025 plot_histories.csv in the notebook")
    args = parser.parse_args()
    try:
        release = verify_packet()
        if args.command == "run":
            replay(args.output, release, args.data_dir, args.histories)
    except (OSError, ValueError, ImportError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
