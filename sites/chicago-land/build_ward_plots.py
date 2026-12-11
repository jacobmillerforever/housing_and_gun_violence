"""Release Ward 27's scored plots and annual model footprints within its current boundary."""
from collections import Counter
import gzip
import hashlib
import json

import duckdb
import numpy as np
import pandas as pd
import shapely
from shapely.geometry import shape

from build_geo import OUT, PORTAL, TO_LOCAL, TO_WORLD, administrative_geographies, assign
from build_geo import packed_rings, projected, write_asset, drawing_rings
from build_pilot import DATA, ROOT, SAMPLE, SITE, STUDY, SUPPLEMENT, YEARS
from build_pilot import addresses, compact, permit_records


WARD = "27"
DEST = SITE / "dist/ward27"


def read_gzip(path):
    with gzip.open(path) as stream:
        return json.load(stream)


def city_roster():
    ward = next(a for a in read_gzip(OUT / "wards.json.gz")["areas"] if a["id"] == WARD)
    groups = read_gzip(OUT / "groups.json.gz")["areas"]
    first_years = {a["id"]: a["first"] for a in groups}
    rows = {}
    for group in ward["groups"] + (["unassigned"] if ward["outsidePanel"] else []):
        for row in read_gzip(OUT / "groups" / f"{group}.json.gz")["rows"]:
            if row[7] == WARD:
                if row[0] in rows:
                    raise ValueError(f"Duplicate city map plot {row[0]}")
                rows[row[0]] = (row, group, first_years.get(group))
    if len(rows) != ward["total"]:
        raise ValueError("Ward roster differs from the published city map")
    return ward, rows


def plot_attributes(db, ids):
    db.register("wanted", pd.DataFrame({"plot_id": ids}))
    fixed = dict(db.execute("""
        SELECT plot_id,replacement_history FROM read_parquet(?) JOIN wanted USING(plot_id)
        """, [str(ROOT / "output/site-state-v12/parcel_histories_2010_2025.parquet")]).fetchall())
    db.register("fixed", pd.DataFrame({"plot_id": list(fixed)}))
    additional = db.execute("""
        SELECT plot_id,string_agg(predicted_state,'' ORDER BY year),count(*),count(DISTINCT year),
               min(year),max(year)
        FROM read_parquet(?) JOIN wanted USING(plot_id) ANTI JOIN fixed USING(plot_id)
        GROUP BY plot_id
        """, [str(SUPPLEMENT / "annual_scores/*.parquet")]).fetchall()
    histories = fixed.copy()
    for pid, history, n, ny, first, last in additional:
        if (n, ny, first, last) != (16, 16, 2010, 2025):
            raise ValueError(f"Incomplete supplemental model history for {pid}")
        histories[pid] = history
    if set(histories) != set(ids) or any(len(h) != 16 or set(h) - set("RVBCNAYO") for h in histories.values()):
        raise ValueError("Incomplete scored ward roster")
    aliases = addresses(db, ids)
    members = dict(db.execute("""
        SELECT plot_id,list(pin10 ORDER BY pin10) FROM read_parquet(?) JOIN wanted USING(plot_id)
        GROUP BY plot_id
        """, [str(SAMPLE / "parcel_plot_crosswalk.parquet")]).fetchall())
    return fixed, histories, aliases, members


def footprints(db, year, ids):
    table = db.execute("""
        SELECT plot_id,geometry_wkb,geometry_year,image_geometry_basis,geometry_sha256
        FROM read_parquet(?) JOIN wanted USING(plot_id) ORDER BY plot_id
        """, [str(SAMPLE / f"annual/plots_{year}.parquet")]).fetchall()
    if [r[0] for r in table] != ids:
        raise ValueError(f"Missing or duplicate ward geometry in {year}")
    wkb = np.asarray([bytes(r[1]) for r in table], dtype=object)
    if any(hashlib.sha256(value).hexdigest() != rec[4] for value, rec in zip(wkb, table, strict=True)):
        raise ValueError(f"Model footprint digest mismatch in {year}")
    points = shapely.point_on_surface(shapely.from_wkb(wkb))
    lonlat = shapely.get_coordinates(projected(points, TO_WORLD)).round(6)
    return table, wkb, points, lonlat


def annual_shapes(db, ids, wards, metadata):
    baseline, wkb, points, xy = footprints(db, 2025, ids)
    if not np.all(assign(points, wards) == WARD):
        raise ValueError("A 2025 scoring footprint's representative point is assigned to another ward")
    origin = xy.min(axis=0)
    base = [[*point.tolist(), ring] for point, ring in zip(xy, packed_rings(wkb, origin), strict=True)]
    for rec, coords in zip(baseline, xy, strict=True):
        row = metadata[rec[0]][0]
        if row[1:3] != coords.tolist() or row[12] != rec[2]:
            raise ValueError("2025 ward footprint disagrees with the published city map")
    years = {}
    shapes = []
    shape_index = {}
    for year in YEARS:
        if year == 2025:
            table = baseline
            cohort = base
        else:
            table, wkb, _, xy = footprints(db, year, ids)
            cohort = [[*point.tolist(), ring] for point, ring in zip(xy, packed_rings(wkb, origin), strict=True)]
        changes, refs = [], []
        for i, (rec, geom) in enumerate(zip(table, cohort, strict=True)):
            if not geom[2]:
                raise ValueError(f"Empty footprint for {ids[i]} in {year}")
            if rec[2] != year or rec[3] != "dated_parcel":
                refs.append([i, rec[2]])
            if geom != base[i]:
                key = json.dumps(geom, separators=(",", ":"))
                if key not in shape_index:
                    shape_index[key] = len(shapes)
                    shapes.append(geom)
                changes.append([i, shape_index[key]])
        years[year] = {"overrides": changes, "referenceYears": refs}
    return base, origin.tolist(), shapes, years


def case_counts(wards):
    victims = pd.read_csv(DATA / "shooting_victims.csv", usecols=["case_number","event_time","source_row",
        "valid_coordinate","longitude","latitude"], parse_dates=["event_time"])
    ordered = victims.sort_values(["event_time","source_row"])
    dates = ordered.drop_duplicates("case_number").set_index("case_number").event_time.dt.year
    located = ordered[ordered.valid_coordinate].drop_duplicates("case_number").set_index("case_number")
    points = projected(shapely.points(located.longitude, located.latitude), TO_LOCAL)
    return Counter(dates.loc[located.index[assign(points, wards) == WARD]])


def main():
    DEST.mkdir(exist_ok=True, parents=True)
    ward, metadata = city_roster()
    ids = sorted(metadata)
    wards = administrative_geographies()["wards"]
    raw = next(row for row in json.loads((PORTAL / "ward_rows.json").read_bytes()) if row["ward"] == WARD)
    boundary = shape(raw["the_geom"])
    with duckdb.connect(config={"threads": 2, "memory_limit":"520MB"}) as db:
        fixed, histories, aliases, members = plot_attributes(db, ids)
        episodes = pd.read_csv(STUDY / "parcel_episodes.csv", dtype={"block_group_geoid":str})
        episodes = episodes[episodes.plot_id.isin(ids)]
        onsets = episodes.groupby("plot_id").construction_onset.min().astype(int).to_dict()
        arrivals = episodes.groupby("plot_id").housing_arrival.min().astype(int).to_dict()
        if set(onsets) - fixed.keys() or len(fixed) != ward["study"]:
            raise ValueError("Ward cohort assignments disagree")
        for rec in episodes.itertuples():
            if metadata[rec.plot_id][1] != rec.block_group_geoid or histories[rec.plot_id][rec.housing_arrival-2010] != "R":
                raise ValueError("Ward treatment episode disagrees with the paper")
        demos, builds = permit_records(db, wards.at[WARD], aliases, onsets)
        for rec in demos:
            if not rec["plotId"]:
                rec["matchMethod"] = "permit location within the ward"
        write_asset(DEST / "plot-permits.json.gz", {"permits": demos, "constructionPermits": builds})
        base, origin, shapes, years = annual_shapes(db, ids, wards, metadata)
    rows = []
    for i, pid in enumerate(ids):
        static, group, first = metadata[pid]
        if static[3] != histories[pid][-1] or static[6] != onsets.get(pid, 0):
            raise ValueError("Annual histories or conversion episodes differ from the city map")
        row = list(static)
        row[1], row[2], row[10] = base[i]
        row.extend([aliases[pid][0] if aliases[pid] else None, histories[pid], members[pid],
                    int(pid in fixed), group, first if pid in fixed else None])
        rows.append(row)
    write_asset(DEST / "plots.json.gz", {"origin": origin, "rows": rows})
    write_asset(DEST / "plot-years.json.gz", {"group": WARD, "firstYear": 2010, "lastYear": 2025,
        "plotIds": ids, "shapes": shapes, "arrivals": [[i, arrivals[pid]] for i,pid in enumerate(ids) if pid in arrivals],
        "years": years})
    shootings = case_counts(wards)
    if shootings[2025] != ward["shootings"]:
        raise ValueError("Incident count differs from 2025 city ward layer")
    available = Counter(p["date"][:4] for p in demos)
    stats = []
    for i, year in enumerate(YEARS):
        counts = Counter(h[i] for h in histories.values())
        stats.append(dict(year=year,vacant=counts["V"],housing=counts["R"],construction=counts["C"],
            studyVacant=sum(h[i] == "V" for h in fixed.values()),states=dict(counts),
            conversions=int(episodes.construction_onset.eq(year).sum()),shootings=shootings[year],
            demolitionPermits=available[str(year)]))
    inventory_vacant = sum(row[3] == "V" and row[11] for row in rows)
    if stats[-1]["studyVacant"] != ward["studyVacant"] or inventory_vacant != ward["vacant"]:
        raise ValueError("Ward vacancy counts differ from the 2025 city release")
    demolished = next((p["plotId"] for p in reversed(demos) if p["plotId"] and
                       histories[p["plotId"]].endswith("V") and "R" in histories[p["plotId"]]), None)
    examples = dict(conversion=next((p["plotId"] for p in reversed(builds)
                         if p["plotId"] in arrivals and histories[p["plotId"]].endswith("R")), next(iter(onsets),None)),
        demolition=demolished, vacant=next((row[0] for row in rows if row[14] == "V"*16 and row[4]=="city"),None),
        housing=next((row[0] for row in rows if row[14]=="R"*16),None))
    overview = {**ward, "bounds":list(boundary.bounds), "rings":drawing_rings(boundary, 8),
        "eligible":len(rows), "eligibleVacant":stats[-1]["vacant"], "vacant":stats[-1]["vacant"],
        "inventoryVacant":inventory_vacant, "first":None,
        "demolitionPermits":len(demos), "shootings":sum(s["shootings"] for s in stats),
        "shootings2025":shootings[2025], "years":stats,"examples":examples,
        "eligibility":"Scored plots assigned to Ward 27 by the representative point of the 2025 model footprint, using the ward boundaries effective May 2023.",
        "sources":{"model":"V12 annual plot histories, 2010–2025",
                   "boundaries":"https://data.cityofchicago.org/d/p293-wvbd",
                   "permits":"https://data.cityofchicago.org/d/ydr8-5enu",
                   "shootings":"https://data.cityofchicago.org/d/gumc-mgzr"}}
    compact(DEST / "overview.json", overview)
    write_asset(DEST / "overview.json.gz", overview)
    print(f"Ward {WARD}: {len(rows)} scored plots x 16 years, {len(fixed)} study plots, "
          f"{len(shapes)} changed footprints, {len(onsets)} converted plots, {len(demos)} wrecking permits, "
          f"{overview['shootings']} recorded shooting incidents.", flush=True)


if __name__ == "__main__":
    main()
