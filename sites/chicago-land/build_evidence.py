"""Rebuild the pilot's read-only evidence files from the paper and dated source snapshots."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re

import duckdb
import pandas as pd
from permit_text import public_permit_description


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RESEARCH = ROOT / "data/interim/research"
TRAINING = RESEARCH / "cmap_training_sample_v1"
PAPER = ROOT / "paper/replication/data"
EXHIBIT = ROOT / "output/vacancy-2025-five-inventories"
DEST = HERE / "dist/pilot/records"
VINTAGES = [2010, 2013, 2015, 2020, 2023]
YEARS = range(2010, 2026)
PERMITS = {
    "new_construction": "new construction", "demolition": "demolition",
    "addition_renovation": "addition or renovation", "garage_accessory": "garage or accessory structure",
    "other_building": "other building work", "trade": "trade"
}
OWNERS = {"city": "City of Chicago", "county": "Cook County or Cook County Land Bank",
          "other_public": "Other public owner", "certificate": "Forfeited tax certificate",
          "private": "Private, no listed certificate", "unresolved": "Mixed or unresolved"}


def write(path, obj):
    payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    temp = path.with_suffix(".tmp")
    temp.write_text(payload,encoding="utf-8")
    temp.replace(path)


def text(value):
    if pd.isna(value) or value == "__MISSING__":
        return None
    return str(value).strip() or None


def number(value):
    return None if pd.isna(value) else int(round(float(value)))


def history_roster(db, group):
    ids = pd.read_csv(PAPER/"plot_geography.csv", dtype=str).query("block_group == @group").plot_id
    if ids.empty or ids.duplicated().any():
        raise ValueError(f"Missing or repeated paper plot IDs for {group}")
    db.register("paper_plots", ids.to_frame())
    histories = db.execute("""select h.* from read_csv(?,all_varchar=true) h
                              join paper_plots using(plot_id) order by plot_id""",
                           [str(PAPER/"plot_histories.csv")]).df().set_index("plot_id")
    assert len(histories) == len(ids)
    histories = histories[[str(y) for y in YEARS]].agg("".join,axis=1)
    original = db.execute("""select plot_id,replacement_history from read_parquet(?)
                             join paper_plots using(plot_id) order by plot_id""",
                          [str(ROOT/"output/site-state-v12/parcel_histories_2010_2025.parquet")]).df().set_index("plot_id")
    assert histories.equals(original.replacement_history) and histories.str.fullmatch("[RNBCAYOV]{16}").all()
    geo_file = HERE/"dist/pilot/plots.json"
    geo = json.loads(geo_file.read_bytes())
    all_ids = pd.DataFrame({"plot_id":[r[0] for r in geo["rows"]]})
    assert all_ids.plot_id.is_unique and set(ids).issubset(all_ids.plot_id)
    db.register("wanted",all_ids)
    supplemental = db.execute("""select s.plot_id,string_agg(s.predicted_state,'' order by s.year) history
        from read_parquet(?) s join wanted using(plot_id) anti join paper_plots using(plot_id)
        group by s.plot_id having count(*)=16 and count(distinct s.year)=16""",
        [str(EXHIBIT/"annual_scores/*.parquet")]).df().set_index("plot_id").history
    combined = pd.concat([histories,supplemental]).sort_index()
    assert set(combined.index) == set(all_ids.plot_id) and combined.str.fullmatch("[RNBCAYOV]{16}").all()
    return combined, set(ids)


def member_addresses(db):
    members = db.execute("""select m.plot_id,m.pin10 from read_parquet(?) m join wanted using(plot_id)
                            order by m.plot_id,m.pin10""",
                         [str(TRAINING/"parcel_plot_crosswalk.parquet")]).df()
    assert not members.pin10.duplicated().any()
    db.register("pilot_members",members)
    # Use the property street address. Every owner and mailing field stays in the local catalog.
    locations = db.execute("""select distinct m.plot_id,m.pin10,a.prop_address_full as address,
                                  try_cast(a.year as int) as year from pilot_members m
                                  join review.addresses a on m.pin10=a.pin10
                                  where nullif(trim(a.prop_address_full),'') is not null
                                    and try_cast(a.year as int) between 2010 and 2025
                                  order by m.plot_id,year desc,m.pin10,address""").df()
    loc = locations.drop_duplicates("plot_id").set_index("plot_id")
    return members.groupby("plot_id").pin10.agg(list).to_dict(), loc.to_dict("index")


def permit_key(value):
    return re.sub(r"^B(?=\d)", "", str(value or "").upper())


def permit_records(db, overview):
    city = db.execute("""select distinct m.plot_id,cast(try_cast(p.issue_date as date) as varchar) as date,
            p.permit_ as number, p.permit_type as type,p.work_description as description
            from pilot_members m join review.permit_links l on l.pin10=m.pin10
            join review.city_permits p on p.id=l.id
            where year(try_cast(p.issue_date as date)) between 2010 and 2025""").df()
    city["source"] = "Chicago Department of Buildings"
    assessor = db.execute("""select distinct m.plot_id,cast(try_cast(a.date_issued as date) as varchar) as date,
            coalesce(nullif(a.permit_number,''),nullif(a.local_permit_number,'')) as number,
            a.job_code_primary as type,a.work_description as description
            from pilot_members m join review.assessor_permits a on a._pin10=m.pin10
            where year(try_cast(a.date_issued as date)) between 2010 and 2025""").df()
    assessor["source"] = "Cook County Assessor"
    records = defaultdict(list)
    for row in pd.concat([city,assessor]).sort_values(["date","number","source"]).itertuples():
        records[(row.plot_id,int(row.date[:4]))].append(dict(source=row.source,date=row.date,
            number=text(row.number),type=text(row.type),description=public_permit_description(text(row.description)),matchMethod="member parcel number"))
    # The map's permit exhibit adds permits whose public location or number was
    # matched independently of the original plot-PIN model input crosswalk.
    for kind, source in (("Demolition",overview["permits"]),("New construction",overview["constructionPermits"])):
        for item in source:
            if not item.get("plotId"):
                continue
            date = item["date"]
            assert date[:4].isdigit() and int(date[:4]) in YEARS
            plot_records = records[item["plotId"],int(date[:4])]
            match = next((r for r in plot_records if r["source"] == "Chicago Department of Buildings"
                          and permit_key(r["number"]) == permit_key(item["number"])),None)
            if match:
                match["matchMethod"] += " and " + item["matchMethod"]
            else:
                plot_records.append({"source":"Chicago Department of Buildings","date":date,
                    "number":item["number"],"type":kind,"description":public_permit_description(item.get("description")),
                    "matchMethod":item["matchMethod"]})
    for rows in records.values():
        rows.sort(key=lambda r:(r["date"],r["source"],str(r["number"])))
    return records


def assessor_classes(db):
    columns = """select distinct m.plot_id,try_cast(a.year as int) as year,
        a.pin,a.class"""
    fields = """from pilot_members m join review.{} a on m.pin10=a._pin10
        where try_cast(a.year as int) between 2010 and 2025 and nullif(trim(a.class),'') is not null"""
    rows = db.execute(columns + ", 'Parcel universe' as source " + fields.format("universe") +
        " union all " + columns + ", 'Building characteristics' as source " + fields.format("characteristics") +
        " order by plot_id,year,pin,class,source").fetchall()
    out = defaultdict(list)
    for plot, year, pin, code, source in rows:
        out[plot,year].append({"pin":pin,"code":code,"source":source})
    return out


def inventories(db):
    book = json.loads((ROOT/"config/cmap_review_codebook_v1.json").read_bytes())["codes"]
    result = defaultdict(list)
    for year in VINTAGES:
        annual = str(TRAINING/f"annual/plots_{year}.parquet")
        rows = db.execute("""with points as (select p.* from read_parquet(?) p join wanted using(plot_id)
            where p.dated_geometry_available), intersections as (
            select p.plot_id,o.code,o.share from points p join read_parquet(?) o using(pin10)
            where p.member_count=1 union all
            select o.plot_id,o.code,o.share from read_parquet(?) o join points p using(plot_id)
            where p.member_count>1)
            select plot_id,code,sum(share) as share from intersections
            where share>0 group by plot_id,code order by plot_id,share desc,code""",
            [annual,str(TRAINING/f"cmap/overlaps_{year}.parquet"),
             str(TRAINING/f"targets/combined_overlaps_{year}.parquet")]).df()
        for row in rows.itertuples():
            code = str(row.code)
            result[(row.plot_id,year)].append({"name":book.get(code,["Land use"])[0],
                                               "code":code,"share":round(float(row.share),8)})
    return result


def geometry(db):
    rows = []
    for year in YEARS:
        rows.append(db.execute("""select a.plot_id,a.year,a.geometry_year,a.image_geometry_basis,
                    i.wide_available,i.close_available from read_parquet(?) a join wanted using(plot_id)
                    left join read_parquet(?) i on a.plot_id=i.plot_id and a.year=i.year""",
                    [str(TRAINING/f"annual/plots_{year}.parquet"),
                     str(TRAINING/f"images/committed_{year}.parquet")]).df())
    result = pd.concat(rows).set_index(["plot_id","year"])
    assert result.index.is_unique
    return result.to_dict("index")


def model_inputs(db):
    fields = ["plot_id", "year", "assessor_class_mode", "building_area_max","assessed_building_value",
              "permit_source_coverage_current", *[f"permit_{k}_count_current" for k in PERMITS]]
    path = RESEARCH/"homework_v10_full/tabular/shard=*/*.parquet"
    cols = ",".join(fields)
    features = db.execute(f"""select {cols} from read_parquet(?) join paper_plots using(plot_id)
        union all select {cols} from read_parquet(?) join wanted using(plot_id)
        anti join paper_plots using(plot_id)""",
        [str(path),str(EXHIBIT/"features/*.parquet")]).df().set_index(["plot_id","year"])
    assert features.index.is_unique
    return features.to_dict("index")


def ownership(db):
    rows = db.execute("""select plot_id,map_status,certificate_on_any_member from read_parquet(?)
        join wanted using(plot_id) where state_2025='V'""", [str(EXHIBIT/"plots_2025.parquet")]).df()
    return rows.set_index("plot_id").to_dict("index")


def year_row(plot, year, state, features, matches, permits, geom, class_names):
    code = text(features["assessor_class_mode"])
    assessor = class_names.get(code,{}).get("description","Assessor classification") if code else None
    counts = {k:number(features[f"permit_{k}_count_current"]) for k in PERMITS}
    summary = None
    coverage = number(features["permit_source_coverage_current"])
    if coverage and all(n is not None for n in counts.values()):
        summary = " · ".join(f"{n} {PERMITS[k]}" for k,n in counts.items() if n)
        if not summary:
            summary = "No matched permits in model inputs"
    cmap = None
    if matches:
        major = matches[0]
        cmap = f"{major['name']} ({major['code']}), {100*major['share']:.0f}% of plot"
        known = sum(m["share"] for m in matches if m["code"] != "9999")
        if known < .99 or sum(m["share"] for m in matches) > 1.001:
            cmap += " · incomplete inventory coverage"
    geometry_year = number(geom["geometry_year"])
    return {"year":year,"state":state,"assessor":f"{assessor} (class {code})" if code else None,
            "buildingArea":number(features["building_area_max"]),
            "assessedBuildingValue":number(features["assessed_building_value"]),
            "cmap":cmap,"cmapRecords":matches,"permitRecords":permits,"permits":summary,
            "geometryYear":geometry_year,"geometryBasis":text(geom["image_geometry_basis"]),
            "modelImageViews":{"wide":bool(geom["wide_available"]) if pd.notna(geom["wide_available"]) else None,
                               "close":bool(geom["close_available"]) if pd.notna(geom["close_available"]) else None}}


def main(group):
    overview = json.loads((HERE/"dist/pilot/overview.json").read_bytes())
    if overview["id"] != group:
        raise ValueError(f"Build the map for {group} before exporting its evidence.")
    DEST.mkdir(parents=True,exist_ok=True)
    db = duckdb.connect(config={"threads":2,"memory_limit":"512MB"})
    catalog = (RESEARCH/"plot_year_review_v1/catalog.duckdb").as_posix().replace("'","''")
    db.execute(f"attach '{catalog}' as review (read_only)")
    histories, paper_plots = history_roster(db, group)
    pins, address = member_addresses(db)
    permits = permit_records(db, overview)
    classes = assessor_classes(db)
    matches = inventories(db)
    frames = geometry(db)
    features = model_inputs(db)
    owners = ownership(db)
    assert set(frames) == set(features) == {(p,y) for p in histories.index for y in YEARS}
    assert set(pins) == set(histories.index)
    db.close()
    class_names = json.loads((ROOT/"config/assessor_class_descriptions.json").read_bytes())["entries"]
    summary = Counter()
    for plot, history in histories.items():
        location = address.get(plot,{})
        owner = owners.get(plot,{})
        rows = []
        for y, state in zip(YEARS,history):
            row = year_row(plot,y,state,features[(plot,y)],matches[(plot,y)],permits[(plot,y)],
                           frames[(plot,y)],class_names)
            row["assessorRecords"] = classes[(plot,y)]
            rows.append(row)
            for field in ["assessor","assessedBuildingValue","buildingArea","permits","cmap"]:
                summary[field] += row[field] is not None
            summary["permitRecords"] += len(row["permitRecords"])
            summary["plotYearsWithPermitRecords"] += bool(row["permitRecords"])
        data = {"id":plot,"address":text(location.get("address")),"addressYear":location.get("year"),
                "pins":pins[plot],"history":history,"paperCohort":plot in paper_plots,"group":group,"years":rows,
                "ownership":OWNERS.get(owner.get("map_status")),"certificate":owner.get("certificate_on_any_member")}
        write(DEST/f"{plot}.json",data)
        summary["plots"] += 1
        summary["plotYears"] += len(rows)
        summary["addresses"] += bool(data["address"])
        summary["vacantPlotsWithOwnership"] += bool(data["ownership"])
    # A new group requires an empty/dedicated output tree rather than silently exposing the previous pilot.
    if {p.stem for p in DEST.glob("plot_*.json")} != set(histories.index):
        raise ValueError("Unexpected plot files in pilot/records. Use a clean output tree when switching groups.")
    print(json.dumps({"blockGroup":group,"studyPlots":len(paper_plots),**summary},indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group",default="170314207003")
    main(parser.parse_args().group)
