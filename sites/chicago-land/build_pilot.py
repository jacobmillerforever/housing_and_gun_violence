"""Export a block group from the frozen study and the supplemental 2025 scores.

Run with the study's Python environment. The bounding-box query reads only nearby
plot footprints. First-year treatment and incident counts come from the paper.
"""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re

import duckdb
import numpy as np
import pandas as pd
import shapely
from shapely.geometry import Point, shape

from build_geo import area_name, drawing_rings, packed_rings, projected, TO_WORLD, TO_LOCAL
from permit_text import public_permit_description


SITE = Path(__file__).resolve().parent
ROOT = SITE.parents[1]
DATA = ROOT / "paper/replication/data"
RESEARCH = ROOT / "data/interim/research"
SAMPLE = RESEARCH / "cmap_training_sample_v1"
STUDY = ROOT / "output/citywide-shooting-report-v12"
SUPPLEMENT = ROOT / "output/vacancy-2025-five-inventories"
YEARS = range(2010, 2026)
OWNER_TYPES = ("city", "county", "certificate", "private", "other_public", "unresolved")
DEFAULT_GROUP = "170314207003"


def compact(path, obj):
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    temp = path.with_suffix(".tmp")
    temp.write_text(body, encoding="utf-8")
    temp.replace(path)


def addresses(db, selected):
    db.register("selected_ids", pd.DataFrame({"plot_id": list(selected)}))
    paths = sorted(str(p) for p in (ROOT/"data/interim/addresses").glob("*/2025/*.parquet"))
    records = db.execute("""
        SELECT DISTINCT m.plot_id, upper(trim(a.prop_address_full))
        FROM selected_ids JOIN read_parquet(?) m USING(plot_id)
        JOIN read_parquet(?) a USING(pin10)
        WHERE nullif(trim(a.prop_address_full), '') IS NOT NULL ORDER BY 1,2
        """, [str(SAMPLE/"parcel_plot_crosswalk.parquet"), paths]).fetchall()
    aliases = defaultdict(list)
    for plot_id, address in records:
        aliases[plot_id].append(address)
    # The assembled research catalog also has historical property addresses.
    with duckdb.connect(str(RESEARCH/"plot_year_review_v1/catalog.duckdb"), read_only=True) as review:
        review.register("selected_ids", pd.DataFrame({"plot_id": list(selected)}))
        for plot_id, address in review.execute("""
                SELECT plot_id,address FROM selected_ids JOIN search_index USING(plot_id)
                WHERE trim(address)<>'' ORDER BY plot_id""").fetchall():
            if address not in aliases[plot_id]:
                aliases[plot_id].append(address)
    return aliases


def geographic_name(lonlat, file, field):
    source = ROOT/"data/raw/plot_review_geography_v1"/file
    with source.open(encoding="utf8") as stream:
        regions = sorted(((row[field], shape(row["the_geom"])) for row in json.load(stream)),
                         key=lambda x: int(x[0]))
    areas = [""] * len(lonlat)
    for key, geom in regions:
        for index in np.flatnonzero(shapely.covers(geom, lonlat)):
            if not areas[index]:
                areas[index] = key
    return areas


def extract_plots(db, group, boundary):
    # Keep the paper's original group assignment even in rare edge cases. An
    # additional plot has to have an actual released 16-year model score.
    fixed = db.execute("""
        SELECT plot_id FROM read_csv_auto(?) WHERE cast(block_group AS VARCHAR)=?
        """, [str(DATA/"plot_geography.csv"), group]).fetchdf()
    if not len(fixed):
        raise ValueError("The block group has no plots in the fixed study cohort.")
    db.register("fixed_ids", fixed)
    xmin, ymin, xmax, ymax = boundary.bounds
    nearby = db.execute("""
        SELECT plot_id,pin10,geometry_wkb,geometry_year FROM read_parquet(?)
        WHERE (xmin<=? AND xmax>=? AND ymin<=? AND ymax>=?) OR plot_id IN (SELECT plot_id FROM fixed_ids)
        """, [str(SAMPLE/"annual/plots_2025.parquet"), xmax, xmin, ymax, ymin]).fetchdf()
    nearby["geometry_wkb"] = nearby.geometry_wkb.map(bytes)
    pts = shapely.point_on_surface(shapely.from_wkb(nearby.geometry_wkb.to_numpy()))
    keep = shapely.covers(boundary, pts) | nearby.plot_id.isin(fixed.plot_id)
    nearby = nearby[keep].set_index("plot_id")
    db.register("nearby_ids", pd.DataFrame({"plot_id": nearby.index}))
    study_path = str(ROOT/"output/site-state-v12/parcel_histories_2010_2025.parquet")
    histories = dict(db.execute("""
        SELECT plot_id,replacement_history FROM read_parquet(?) JOIN fixed_ids USING(plot_id)
        """, [study_path]).fetchall())
    assert len(histories) == len(fixed)
    supplemental = db.execute("""
        SELECT a.plot_id, string_agg(predicted_state,'' ORDER BY year),count(*),count(DISTINCT year)
        FROM read_parquet(?) a JOIN nearby_ids USING(plot_id) ANTI JOIN read_parquet(?) f USING(plot_id)
        GROUP BY a.plot_id
        """, [str(SUPPLEMENT/"annual_scores/*.parquet"), study_path]).fetchall()
    for plot_id, history, n, nyears in supplemental:
        assert n == nyears == 16
        histories[plot_id] = history
    assert all(re.fullmatch("[RVBCNAYO]{16}", history) for history in histories.values())
    selected = nearby.loc[sorted(histories)].copy()
    world_pts = projected(shapely.point_on_surface(shapely.from_wkb(selected.geometry_wkb.to_numpy())), TO_WORLD)
    selected["lon"] = shapely.get_x(world_pts)
    selected["lat"] = shapely.get_y(world_pts)
    selected["ward"] = geographic_name(world_pts, "ward_rows.json", "ward")
    selected["community"] = geographic_name(world_pts, "community_rows.json", "area_numbe")
    selected["study"] = selected.index.isin(fixed.plot_id)
    selected["history"] = selected.index.map(histories)
    aliases = addresses(db, selected.index)
    members = dict(db.execute("""
        SELECT plot_id,list(pin10 ORDER BY pin10) FROM selected_ids
        JOIN read_parquet(?) USING(plot_id) GROUP BY plot_id""",
        [str(SAMPLE/"parcel_plot_crosswalk.parquet")]).fetchall())
    owners = db.execute("""
        SELECT plot_id,state_2025, map_status, certificate_on_any_member
        FROM selected_ids JOIN read_parquet(?) USING(plot_id)
        """, [str(SUPPLEMENT/"plots_2025.parquet")]).fetchdf().set_index("plot_id")
    for plot_id, value in owners.state_2025.items():
        assert histories[plot_id][-1] == value
    selected["inventory"] = selected.index.isin(owners.index)
    selected["owner"] = owners.map_status.reindex(selected.index).fillna("")
    selected["certificate"] = owners.certificate_on_any_member.reindex(selected.index).fillna(False).astype(bool)
    return selected, aliases, members


def address_key(value):
    # Compare street addresses, dropping apartment/suite information after the street suffix.
    address = re.sub(r"[^A-Z0-9 ]", " ", value.upper()).replace(" SAINT ", " ST ")
    address = " ".join(address.split())
    m = re.match(r"^(.+? (?:AVE|ST|RD|PL|DR|BLVD|CT|TER|PKWY))(?: (?:APT|UNIT|HSE|FL|STE|\d).*|$)", address)
    return m[1] if m else address


def permit_records(db, boundary, aliases, episodes):
    by_address = defaultdict(set)
    for plot_id, names in aliases.items():
        for addr in names:
            by_address[address_key(addr)].add(plot_id)
    prior_links = db.execute("""
        SELECT distinct plot_id, number FROM read_parquet(?) JOIN selected_ids USING(plot_id)
        WHERE number IS NOT NULL""",
        [str(RESEARCH/"vacancy_tabular_v1/events/permit_events.parquet")]).fetchall()
    by_number = defaultdict(set)
    for plot_id, number in prior_links:
        by_number[str(number).upper().lstrip("B")].add(plot_id)
    snapshot = ROOT/"data/interim/city_permits/2026-09-21T1652530420770000-1c9873"
    files = [str(p) for p in snapshot.glob("*/*.parquet") if p.parent.name in set(map(str,YEARS))]
    west,south,east,north = projected(boundary,TO_WORLD).bounds
    permits = db.execute("""
        SELECT DISTINCT permit_,cast(issue_date AS DATE) issued,
               concat_ws(' ',street_number,street_direction,street_name),work_description,permit_type,
               try_cast(longitude AS DOUBLE) lon,try_cast(latitude AS DOUBLE) lat
        FROM read_parquet(?)
        WHERE regexp_matches(upper(permit_type),'WRECK|DEMOLITION|NEW CONSTRUCTION')
          AND lon BETWEEN ? AND ? AND lat BETWEEN ? AND ?
          AND year(issued) BETWEEN 2010 AND 2025
        ORDER BY issued,permit_""",[files,west,east,south,north]).fetchall()
    demo, construction = [], []
    seen = set()
    for number, issued, address, description, kind, lon, lat in permits:
        if number in seen or not boundary.covers(projected(Point(lon,lat),TO_LOCAL)):
            continue
        seen.add(number)
        links = by_number[number.lstrip("B")] & by_address[address_key(address)]
        method = "linked permit number and parcel address"
        if not links:
            links = by_address[address_key(address)]
            method = "city permit and parcel address"
        plot_id = next(iter(links)) if len(links)==1 else None
        item = dict(number=number,date=issued.isoformat(),address=address,description=public_permit_description(description),
                    plotId=plot_id,matchMethod=method if plot_id else "permit location within the block group")
        if "WRECK" in kind.upper() or "DEMOL" in kind.upper():
            demo.append(item)
        elif plot_id in episodes and 0 <= episodes[plot_id] - issued.year <= 2:
            # These records document the actual project scopes for conversion plots.
            # Preserve their descriptions: the City's permit type alone also covers work on porches.
            construction.append(item)
    return demo, construction


def export(group, out):
    out.mkdir(exist_ok=True, parents=True)
    db = duckdb.connect(config={"threads":2,"memory_limit":"350MB","max_temp_directory_size":"0B"})
    bg = pd.read_parquet(RESEARCH/"homework_v10_full/block_groups/geography.parquet",
                         columns=["geometry_wkb_3435"], filters=[("block_group_geoid","=",group)])
    if len(bg) != 1:
        raise ValueError("Unknown study block group: " + group)
    boundary = shapely.from_wkb(bg.geometry_wkb_3435.iloc[0])
    plots, aliases, members = extract_plots(db,group,boundary)
    ep = pd.read_csv(STUDY/"parcel_episodes.csv",dtype={"block_group_geoid":str})
    ep = ep[ep.block_group_geoid.eq(group)]
    episodes = ep.groupby("plot_id").construction_onset.min().astype(int).to_dict()
    assert set(episodes) <= set(plots[plots.study].index)
    demo, permits = permit_records(db,boundary,aliases,episodes)
    db.close()
    original = pd.read_parquet(STUDY/"treatment_panel.parquet", filters=[("block_group_geoid","=",group)]).set_index("year")
    assert set(original.index) == set(YEARS)
    rows, years = [], []
    origin = np.round([plots.lon.min(),plots.lat.min()],6)
    rings = packed_rings(plots.geometry_wkb.to_numpy(),origin)
    for rec, poly in zip(plots.itertuples(), rings, strict=True):
        i = rec.Index
        rows.append([i,round(rec.lon,6),round(rec.lat,6),rec.history[-1],rec.owner,int(rec.certificate),
                     episodes.get(i,0),rec.ward,rec.community,rec.pin10,poly,int(rec.inventory),int(rec.geometry_year),
                     aliases[i][0] if aliases[i] else None,rec.history,members[i],int(rec.study)])
    for offset, year in enumerate(YEARS):
        counts = Counter(plots.history.str[offset])
        fixed_counts = Counter(plots[plots.study].history.str[offset])
        counts_episodes = int(ep.construction_onset.eq(year).sum())
        if offset:
            assert counts_episodes == int(original.at[year,"construction_onset"])
        years.append(dict(year=year,vacant=counts["V"],housing=counts["R"],construction=counts["C"],
                          studyVacant=fixed_counts["V"],states=dict(counts),conversions=counts_episodes,
                          shootings=int(original.at[year,"shootings"]),
                          demolitionPermits=sum(int(p["date"][:4])==year for p in demo)))
    display = projected(boundary.simplify(1),TO_WORLD)
    main_community = plots[plots.study].community.mode().iat[0]
    communities = pd.read_csv(DATA/"community_areas.csv",dtype={"community_area":str}).set_index("community_area")
    counts = Counter(plots.loc[plots.history.str.endswith("V"),"owner"])
    plots_by_state = lambda code: plots[plots.history.str.fullmatch(code+"{16}")]
    steady_vacant = plots_by_state("V")
    city_vacant = steady_vacant[steady_vacant.owner.eq("city")]
    examples = dict(conversion=next(iter(episodes),None),
                    demolition=next((p["plotId"] for p in demo if p["plotId"] and
                                     plots.at[p["plotId"],"history"].endswith("V")),None),
                    vacant=next(iter(city_vacant.index),next(iter(steady_vacant.index),None)),
                    housing=next(iter(plots_by_state("R").index),None))
    if group == DEFAULT_GROUP:
        examples["conversion"] = "plot_f4367580b9d48c1ac116"
        d = next(p for p in demo if p["number"].lstrip("B")=="100976883")
        examples["demolition"] = d["plotId"]
        assert examples["conversion"] in episodes and len(permits) == 4
        assert plots.at[d["plotId"],"history"] == "R"*12+"V"*4
        assert len(rows)==247 and int(plots.study.sum())==241
    state_vacant = plots.history.str.endswith("V")
    summary = dict(id=group,name=area_name(group),community=main_community,
        communityName=str(communities.at[main_community,"community_name"]).title(),
        first=min(episodes.values(),default=None),bounds=np.round(display.bounds,8).tolist(),
        rings=drawing_rings(display),study=int(plots.study.sum()),eligible=len(rows),
        eligibleVacant=int(state_vacant.sum()),vacant=int(state_vacant.sum()),
        studyVacant=int((state_vacant & plots.study).sum()),
        converted=sum(plots.at[p,"history"].endswith("R") for p in episodes),everConverted=len(episodes),
        demolitionPermits=len(demo),shootings=int(original.shootings.sum()),shootings2025=int(original.at[2025,"shootings"]),
        owners={k:counts[k] for k in OWNER_TYPES},certificateAny=int((state_vacant & plots.certificate).sum()),
        years=years,examples=examples,permits=demo,constructionPermits=permits,
        eligibility=("The event study follows plots with usable 2010 boundaries, known CMAP land use on at least "
                     "99% of their area, and residential or vacant residential use on at least half their area. "
                     "Additional plots scored for the 2025 inventory are identified separately."),
        sources=dict(model="V12 annual plot histories, 2010–2025",boundaries="2020 Census block group and 2025 plot footprints",
                     permits="https://data.cityofchicago.org/d/ydr8-5enu",shootings="https://data.cityofchicago.org/d/gumc-mgzr"))
    compact(out/"plots.json",dict(origin=origin.tolist(),rows=rows))
    compact(out/"overview.json",summary)
    print(f"{group}: {len(rows)} scored plots, {summary['study']} in study, {summary['vacant']} vacant, "
          f"{len(episodes)} converted, {len(demo)} demolition permits, {summary['shootings']} shooting incidents.")
    print("Examples",examples)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group",default=DEFAULT_GROUP)
    parser.add_argument("--output",type=Path,default=SITE/"dist/pilot")
    args=parser.parse_args()
    export(args.group,args.output)
