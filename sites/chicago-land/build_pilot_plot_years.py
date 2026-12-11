"""Export annual differences from the Woodlawn pilot's 2025 model footprints."""
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import shapely

from build_geo import TO_WORLD, packed_rings, projected
from build_pilot import SAMPLE, STUDY, YEARS, compact


PILOT = Path(__file__).resolve().parent / "dist/pilot"


def episode_arrivals(group, ids):
    """Date the completed-housing overlay by the released, confirmed dwelling."""
    arrivals = {}
    with (STUDY / "parcel_episodes.csv").open(encoding="utf8", newline="") as stream:
        for row in csv.DictReader(stream):
            if row["block_group_geoid"] == group:
                i = ids.index(row["plot_id"])
                year = int(row["housing_arrival"])
                arrivals[i] = min(year, arrivals.get(i, year))
    return sorted(arrivals.items())


def build():
    base = json.loads((PILOT / "plots.json").read_bytes())
    overview = json.loads((PILOT / "overview.json").read_bytes())
    media = json.loads((PILOT / "media/imagery.json").read_bytes())
    rows = base["rows"]
    ids = [r[0] for r in rows]
    refs = {(pid, y): gy for pid, y, gy in media["referenceRecords"]}
    if len(set(ids)) != len(rows) or len(rows) != overview["eligible"]:
        raise ValueError("Ambiguous pilot plot roster")
    arrivals = episode_arrivals(overview["id"], ids)
    if {i for i, _ in arrivals} != {i for i, r in enumerate(rows) if r[6]}:
        raise ValueError("Pilot conversion roster differs from the paper's confirmed episodes")
    for i, year in arrivals:
        if rows[i][14][year - YEARS.start] != "R" or rows[i][6] > year:
            raise ValueError("Confirmed housing year disagrees with plot history")

    shapes = []
    shape_index = {}
    years = {}
    for year in YEARS:
        table = pq.read_table(SAMPLE / f"annual/plots_{year}.parquet", use_threads=False,
            columns=["plot_id", "geometry_wkb", "geometry_sha256", "geometry_year", "image_geometry_basis"],
            filters=[("plot_id", "in", ids)])
        records = {r["plot_id"]: r for r in table.to_pylist()}
        if len(records) != table.num_rows or set(records) != set(ids):
            raise ValueError(f"Incomplete or repeated geometry in {year}")
        wkb = np.array([records[pid]["geometry_wkb"] for pid in ids], dtype=object)
        points = projected(shapely.point_on_surface(shapely.from_wkb(wkb)), TO_WORLD)
        rings = packed_rings(wkb, np.array(base["origin"]))
        changes = []
        references = []
        for i, pid in enumerate(ids):
            rec = records[pid]
            if not rings[i] or hashlib.sha256(wkb[i]).hexdigest() != rec["geometry_sha256"]:
                raise ValueError(f"Invalid model footprint for {pid} in {year}")
            footprint_year = rec["geometry_year"]
            if footprint_year != year or rec["image_geometry_basis"] != "dated_parcel":
                if refs.get((pid, year)) != footprint_year:
                    raise ValueError(f"Footprint vintage disagrees with the image release for {pid} in {year}")
                references.append([i, footprint_year])
            shape = [round(points[i].x, 6), round(points[i].y, 6), rings[i]]
            if shape != [rows[i][1], rows[i][2], rows[i][10]]:
                key = json.dumps(shape, separators=(",", ":"))
                if key not in shape_index:
                    shape_index[key] = len(shapes)
                    shapes.append(shape)
                changes.append([i, shape_index[key]])
            if year == YEARS.stop - 1 and (changes or rows[i][12] != footprint_year):
                raise ValueError("2025 model footprints disagree with the published pilot geometry")
        stats = overview["years"][year - YEARS.start]
        states = Counter(r[14][year - YEARS.start] for r in rows)
        if year != stats["year"] or states != stats["states"]:
            raise ValueError(f"Model state count mismatch for {year}")
        years[year] = {"overrides": changes, "referenceYears": references}
    if sum(len(y["referenceYears"]) for y in years.values()) != len(refs):
        raise ValueError("Annual footprint vintages disagree with the imagery release")
    result = {"group": overview["id"], "firstYear": YEARS.start, "lastYear": YEARS.stop - 1,
              "plotIds": ids, "shapes": shapes, "arrivals": arrivals, "years": years}
    path = PILOT / "plot-years.json"
    compact(path, result)
    print(f"{len(ids)} plots x {len(years)} years; {len(shapes)} distinct mapped shapes differ "
          f"from 2025; {len(refs)} reference outlines; {path.stat().st_size:,} bytes.")


if __name__ == "__main__":
    build()
