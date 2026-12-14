"""Collect or inspect the administrative sources for a new observation year."""

import argparse
import json
import re
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import yaml
from chicago_infill.download import Socrata, download_socrata
from chicago_infill.local_drive import DriveSetupError, locked_state
from chicago_infill.local_env import load_local_env


ANNUAL_SOURCES = (
    "universe", "addresses", "characteristics", "values", "sales",
    "assessor_permits", "city_permits",
)


def coverage(receipt, year):
    partition = receipt.get("partitions", {}).get(str(year), {})
    rows = partition.get("rows", 0)
    print(f"{receipt['source']}: {year} rows={rows:,}, "
          f"extract={receipt['status']}, run={receipt.get('run', 'unavailable')}")
    return (receipt["status"] == "complete_for_scope" and rows > 0
            and partition.get("status", "complete_for_scope") == "complete_for_scope")


def saved_receipt(edition, source, year):
    """Follow the downloader's exact year and query checkpoint, never filename order."""
    plan = Socrata(edition, source, start=year, end=year)
    folder = edition / "metadata/manifests" / source["name"]
    pinned = plan.checkpoint.is_file()
    if pinned:
        pointer = json.loads(plan.checkpoint.read_bytes())
        path = (edition / pointer["manifest"]).resolve()
    else:
        # An older standalone receipt is unambiguous only if it is the sole candidate.
        candidates = list(folder.glob("*.json"))
        if not candidates:
            return None
        if len(candidates) != 1:
            raise ValueError("Several runs exist. Restore the matching edition checkpoint.")
        path = candidates[0].resolve()
    if path.parent != folder.resolve() or path.suffix != ".json":
        raise ValueError("The selected receipt must belong to this source and edition.")
    receipt = json.loads(path.read_bytes())
    if (receipt["source"] != source["name"] or receipt.get("source_id", source["id"]) != source["id"]
            or receipt.get("run", path.stem) != path.stem
            or receipt.get("scope", plan.scope) != plan.scope
            or (pinned and ("scope" not in receipt or "run" not in receipt))):
        raise ValueError("Receipt source, request scope or run ID differs from this edition.")
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "fetch", "check"))
    parser.add_argument("--year", required=True, type=int, help="Observation year at the source")
    parser.add_argument("--edition", required=True, help="Snapshot label, e.g. first-release")
    parser.add_argument("--runs", type=Path, default=ROOT / "runs")
    parser.add_argument("--source", choices=ANNUAL_SOURCES, action="append",
                        help="Repeat to select feeds. Defaults to all seven.")
    args = parser.parse_args(argv)
    if not 1900 <= args.year <= 2200 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", args.edition):
        parser.error("use a year from 1900 to 2200 and a short alphanumeric edition label")

    edition = args.runs.resolve() / str(args.year) / args.edition
    catalog = yaml.safe_load((ROOT / "config/sources.yaml").read_text(encoding="utf-8"))
    sources = {s["name"]: s for s in catalog["sources"]}
    selected = list(dict.fromkeys(args.source or ANNUAL_SOURCES))
    print(f"Administrative snapshot: {edition}")
    if args.action == "plan":
        for name in selected:
            source = sources[name]
            print(f"{name}: https://{source['domain']}/d/{source['id']}  "
                  f"({source['time_field']}, {args.year})")
        return 0

    if args.action == "fetch":
        load_local_env(ROOT)
    complete = True
    for name in selected:
        if args.action == "fetch":
            try:
                with locked_state(edition / "locks" / name, busy_message=f"Another fetch is collecting {name} in this edition."):
                    receipt = download_socrata(edition, sources[name], start=args.year, end=args.year)
            except DriveSetupError as exc:
                parser.exit(1, f"{exc}\n")
        else:
            try:
                receipt = saved_receipt(edition, sources[name], args.year)
            except (OSError, KeyError, TypeError, ValueError) as exc:
                print(f"{name}: {exc}")
                complete = False
                continue
            if receipt is None:
                print(f"{name}: awaiting collection")
                complete = False
                continue
        if not coverage(receipt, args.year):
            complete = False
    return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
