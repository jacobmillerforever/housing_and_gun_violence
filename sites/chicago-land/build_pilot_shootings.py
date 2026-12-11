"""Export shooting cases, victim outcomes, and annual street-block counts for the pilot."""
from collections import defaultdict
import json
from pathlib import Path
import re

import pandas as pd
import shapely
from shapely.geometry import shape

from build_geo import DATA, RESEARCH, ROOT, TO_LOCAL, TO_WORLD, projected
from build_pilot import compact


PILOT = Path(__file__).resolve().parent / "dist/pilot"
STREETS = ROOT / "data/raw/shooting_geography_references/2026-09-22"
VICTIM_EXPORT = (ROOT / "data/raw/shooting_homicide_victims/2026-09-21T1935345059560000" /
                 "Violence_Reduction_-_Victims_of_Homicides_and_Non-Fatal_Shootings_20260910.csv")


def pilot_cases(group, years):
    cases = selected_cases(years, lambda cases: cases.block_group.eq(group))
    if cases.street_block.isna().any() or cases.street_block.str.strip().eq("").any():
        raise ValueError("A pilot incident is missing its reported street block.")
    return cases


def selected_cases(years, select):
    columns = ["case_number", "victim_id", "event_time", "source_row", "valid_coordinate",
               "block_group", "street_block", "longitude", "latitude"]
    victims = pd.read_csv(DATA / "shooting_victims.csv", usecols=columns,
                          dtype={"block_group": str, "valid_coordinate": "boolean"}, parse_dates=["event_time"])
    ordered = victims.loc[victims.event_time.dt.year.isin(years)].sort_values(["event_time", "source_row"])
    # Assign before subsetting to the pilot: one case can have several victims.
    first = ordered.drop_duplicates("case_number").set_index("case_number")
    cases = ordered.loc[ordered.valid_coordinate].drop_duplicates("case_number").set_index("case_number")
    cases = cases.loc[select(cases)].assign(year=first.event_time.dt.year)
    # The published panel assigns each case to one group. Count all of its
    # gunshot victims, including rows with missing or different coordinates.
    cohort = ordered.loc[ordered.case_number.isin(cases.index), ["case_number", "victim_id"]]
    raw = pd.read_csv(VICTIM_EXPORT, usecols=["CASE_NUMBER", "UNIQUE_ID", "VICTIMIZATION_PRIMARY", "GUNSHOT_INJURY_I"],
                      dtype=str)
    injuries = raw.loc[raw.CASE_NUMBER.isin(cases.index) & raw.GUNSHOT_INJURY_I.eq("YES")].rename(
        columns={"CASE_NUMBER": "case_number", "UNIQUE_ID": "victim_id"})
    matched = cohort.merge(injuries, on=["case_number", "victim_id"], how="outer", validate="one_to_one", indicator=True)
    if not matched._merge.eq("both").all():
        raise ValueError("The gunshot victim roster disagrees with the frozen CPD source export.")
    classified = matched.VICTIMIZATION_PRIMARY.fillna("").str.strip()
    victim_counts = matched.assign(fatal=classified.eq("HOMICIDE"),
                                   nonfatal=classified.ne("") & classified.ne("HOMICIDE"),
                                   unknown=classified.eq("")).groupby("case_number").agg(
        fatal=("fatal", "sum"), nonfatal=("nonfatal", "sum"), unknown=("unknown", "sum"), total=("victim_id", "size"))
    return cases.join(victim_counts, validate="one_to_one").sort_values(["year", "case_number"])


def street_markers(blocks, group):
    geography = pd.read_parquet(RESEARCH / "homework_v10_full/block_groups/geography.parquet",
                                columns=["geometry_wkb_3435"], filters=[("block_group_geoid", "=", group)])
    boundary = shapely.from_wkb(geography.geometry_wkb_3435.item())
    # The Census boundary can be a few feet to either side of a street centerline.
    # Include that roadway when a reported block meets or follows the boundary.
    area = boundary.buffer(5)
    wanted = defaultdict(dict)
    for block in blocks:
        number, street = block.split(" ", 1)
        wanted[street][int(number)] = block
    parts = defaultdict(list)
    for path in sorted(STREETS.glob("streets_[0-9]*.json")):
        if path.name.endswith(".request.json"):
            continue
        for row in json.loads(path.read_bytes()):
            street = " ".join(row.get(key, "") for key in ("pre_dir", "street_nam", "street_typ")).strip()
            if street not in wanted or not row.get("the_geom"):
                continue
            numbers = {int(row.get(key) or 0) // 100 * 100 for key in ("l_f_add", "r_f_add")}
            for number in numbers & wanted[street].keys():
                segment = projected(shape(row["the_geom"]), TO_LOCAL).intersection(area)
                if segment.length > 0:
                    parts[wanted[street][number]].append(segment)
    missing = set(blocks) - parts.keys()
    if missing:
        raise ValueError(f"No pilot street centerline matched {sorted(missing)}")
    centers = {}
    for block, segments in parts.items():
        road = shapely.line_merge(shapely.union_all(segments))
        # If clipping produced disconnected pieces, put the marker on the longest.
        segment = max(shapely.get_parts(road), key=lambda line: line.length)
        midpoint = segment.interpolate(0.5, normalized=True)
        lon, lat = TO_WORLD.transform(midpoint.x, midpoint.y)
        centers[block] = (round(lon, 6), round(lat, 6))
    return centers


def label(block):
    if pd.isna(block) or not str(block).strip():
        return "Reported street block unavailable"
    number, street = block.split(" ", 1)
    street = re.sub(r"(?<=\d)(St|Nd|Rd|Th)\b", lambda m: m[0].lower(), street.title())
    return f"{int(number)} block of {street}"


def incident_records(cases):
    return [dict(caseNumber=r.Index, year=int(r.year), lon=float(r.longitude), lat=float(r.latitude),
                 label=label(r.street_block), fatal=int(r.fatal), nonfatal=int(r.nonfatal),
                 unknown=int(r.unknown), total=int(r.total)) for r in cases.itertuples()]


def main():
    overview = json.loads((PILOT / "overview.json").read_bytes())
    group = overview["id"]
    years = [row["year"] for row in overview["years"]]
    cases = pilot_cases(group, years)
    counts = pd.crosstab(cases.street_block, cases.year).reindex(columns=years, fill_value=0)
    totals = counts.sum(axis=0).tolist()
    if totals != [row["shootings"] for row in overview["years"]] or sum(totals) != overview["shootings"]:
        raise ValueError("Annual historical shooting totals differ from the frozen study panel.")
    centers = street_markers(counts.index, group)
    locations = [dict(label=label(block), lon=centers[block][0], lat=centers[block][1], counts=row.tolist())
                 for block, row in counts.iterrows()]
    incidents = incident_records(cases)
    result = dict(group=group, firstYear=years[0], lastYear=years[-1], total=sum(totals),
                  totals=totals, locations=locations, incidents=incidents,
                  description="One incident per distinct CPD case with a recorded gunshot injury. "
                              "The earliest event sets the year and the first valid reported point sets the block group. "
                              "Fatalities use the victim-specific homicide classification. Published CPD locations are approximate.",
                  source="https://data.cityofchicago.org/d/gumc-mgzr",
                  streets="https://data.cityofchicago.org/d/pr57-gg9e")
    target = PILOT / "shootings.json"
    compact(target, result)
    print(f"{group}: {sum(totals)} incidents on {len(locations)} reported blocks, {target.stat().st_size:,} bytes.")


if __name__ == "__main__":
    main()
