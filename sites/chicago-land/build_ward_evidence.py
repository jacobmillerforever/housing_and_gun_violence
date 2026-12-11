"""Export Ward 27 parcel evidence, sharded for on-demand inspection."""
from collections import Counter, defaultdict
import gzip
import json
from pathlib import Path
import sys

import duckdb
import numpy as np
import pandas as pd
from pyproj import Transformer

import build_evidence as ev
from build_geo import write_asset


WARD = Path(__file__).resolve().parent / "dist/ward27"
TO_METERS = Transformer.from_crs(4326, 3857, always_xy=True)


def configure_archive_reader():
    """Use the study's existing private cloud login, or ADC on a fresh checkout."""
    import chicago_infill
    legacy = ev.ROOT / "archive/legacy-workspace"
    if (legacy / "scripts/stage_full_parcel_run.py").is_file() and str(legacy / "scripts") not in sys.path:
        sys.path.append(str(legacy / "scripts"))
        chicago_infill.__path__.append(str(legacy / "src/chicago_infill"))


def read(name):
    with gzip.open(WARD / name, "rt", encoding="utf8") as f:
        return json.load(f)


def crop_frame(rings, origin):
    # Boundaries are the same dated release outlines displayed on the ward map.
    if not rings:
        return None
    lines = []
    for ring in rings:
        raw = np.array(ring).reshape(-1, 2) / 1e6 + origin
        lines.append(np.column_stack(TO_METERS.transform(raw[:, 0], raw[:, 1])))
    points = np.concatenate(lines)
    left, south = points.min(axis=0)
    right, north = points.max(axis=0)
    side = max(right-left, north-south, 30) * 1.6
    left, south = (left+right-side)/2, (south+north-side)/2
    right, north = left+side, south+side
    path = ""
    for line in lines:
        xy = np.rint(np.column_stack(((line[:, 0]-left)*256/side, (north-line[:, 1])*256/side))).astype(int)
        path += "M" + "L".join(f"{x} {y}" for x,y in xy) + "Z"
    return [*[round(v, 2) for v in (left, south, right, north)], path]


def main():
    base, layers = read("plots.json.gz"), read("plot-years.json.gz")
    rows = base["rows"]
    roster = pd.DataFrame({"plot_id": [r[0] for r in rows]})
    fixed = pd.DataFrame({"plot_id": [r[0] for r in rows if r[16]]})
    assert roster.plot_id.is_unique and set(roster.plot_id) == set(layers["plotIds"])
    assert roster.plot_id.tolist() == layers["plotIds"]
    db = duckdb.connect(config={"threads": 3, "memory_limit": "700MB"})
    db.register("wanted", roster)
    db.register("paper_plots", fixed)
    catalog = (ev.RESEARCH / "plot_year_review_v1/catalog.duckdb").as_posix().replace("'", "''")
    db.execute(f"attach '{catalog}' as review (read_only)")
    pins, addresses = ev.member_addresses(db)
    permits = ev.permit_records(db, read("plot-permits.json.gz"))
    classes = ev.assessor_classes(db)
    print("Read assessor records and permits.", flush=True)
    matches = ev.inventories(db)
    frames = ev.geometry(db)
    features = ev.model_inputs(db)
    owners = ev.ownership(db)
    db.close()
    assert set(pins) == set(roster.plot_id)
    assert len(frames) == len(features) == len(rows)*len(ev.YEARS) and frames.keys() == features.keys()
    book = json.loads((ev.ROOT / "config/assessor_class_descriptions.json").read_bytes())["entries"]
    groups = defaultdict(list)
    for index, row in enumerate(rows):
        groups[row[0][5:7]].append((index, row))
    changes = {int(y): dict(yr["overrides"]) for y, yr in layers["years"].items()}
    target = WARD / "records"
    target.mkdir(exist_ok=True)
    counts = Counter()
    for shard, plots in sorted(groups.items()):
        output = {}
        for idx, base_row in plots:
            plot, history = base_row[0], base_row[14]
            assert len(history) == 16 and sorted(pins[plot]) == sorted(base_row[15])
            addr, owner = addresses.get(plot, {}), owners.get(plot, {})
            crop_ids, crops, years = {}, [], []
            for year, state in zip(ev.YEARS, history, strict=True):
                key = plot, year
                row = ev.year_row(plot, year, state, features[key], matches[key], permits[key], frames[key], book)
                row["assessorRecords"] = classes[key]
                shape_idx = changes[year].get(idx)
                if shape_idx not in crop_ids:
                    rings = base_row[10] if shape_idx is None else layers["shapes"][shape_idx][2]
                    crop_ids[shape_idx] = len(crops)
                    crops.append(crop_frame(rings, base["origin"]))
                row["crop"] = crop_ids[shape_idx]
                years.append(row)
                counts["cropYears"] += bool(crops[row["crop"]])
                counts["permitRecords"] += len(row["permitRecords"])
                counts["assessorYears"] += row["assessor"] is not None
                counts["assessorRecords"] += len(row["assessorRecords"])
                counts["cmapYears"] += bool(row["cmapRecords"])
            output[plot] = dict(id=plot, group=base_row[17], paperCohort=bool(base_row[16]), history=history,
                                address=ev.text(addr.get("address")), addressYear=addr.get("year"),
                                pins=pins[plot], years=years, crops=crops, ownership=ev.OWNERS.get(owner.get("map_status")),
                                certificate=owner.get("certificate_on_any_member"))
        write_asset(target / f"{shard}.json.gz", output)
    if {p.name for p in target.glob("*.json.gz")} != {s+".json.gz" for s in groups}:
        raise ValueError("Unexpected Ward 27 evidence shards.")
    print(json.dumps(dict(plots=len(rows), years=len(rows)*16, shards=len(groups), **counts)))


if __name__ == "__main__":
    main()
