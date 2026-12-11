"""Build range-addressable, read-only citywide parcel evidence and private image lookups.

Each pack contains 256 independently gzipped JSON dictionaries. The first 257
little-endian uint32 offsets index the next two hex digits of a study plot ID.
Builds are atomic at the pack level and retain no archive payloads on disk.
"""
from __future__ import annotations

import argparse
import gzip
from itertools import groupby
import json
from pathlib import Path
import re
import struct

import duckdb

import build_evidence as ev
from permit_text import public_permit_description


OUTPUT = ev.ROOT / "tmp/atlas-citywide-evidence"
HEX = "0123456789abcdef"
HEADER = 257 * 4
FACETS = ("base", "features", "geometry", "cmap", "permits", "classes")
STATES = re.compile(r"[RBNCYOAV]{16}")


def sqlpath(path):
    return "'" + Path(path).as_posix().replace("'", "''") + "'"


def records(cursor):
    while page := cursor.fetchmany(4096):
        yield from page


def db_for_build():
    (OUTPUT / "spill").mkdir(parents=True, exist_ok=True)
    db = duckdb.connect(config={"threads": 3, "memory_limit": "850MB",
                               "temp_directory": str(OUTPUT / "spill"), "max_temp_directory_size":"400MB",
                               "preserve_insertion_order":"false"})
    db.execute(f"attach {sqlpath(ev.RESEARCH/'plot_year_review_v1/catalog.duckdb')} as review (read_only)")
    fixed = sqlpath(ev.ROOT / "output/site-state-v12/parcel_histories_2010_2025.parquet")
    extra = sqlpath(ev.EXHIBIT / "annual_scores/*.parquet")
    inventory = sqlpath(ev.EXHIBIT / "plots_2025.parquet")
    db.execute(f"""create temp table roster as
        select plot_id,replacement_history as history,true as fixed from {fixed}
        union all select e.plot_id,string_agg(e.predicted_state,'' order by e.year),false
        from read_parquet({extra}) e semi join {inventory} i using(plot_id)
        anti join {fixed} f using(plot_id) group by e.plot_id""")
    assert db.execute("""select count(*),count(distinct plot_id),sum(fixed::int),
        count(*) filter(where regexp_full_match(history,'[RBNCYOAV]{16}')) from roster""").fetchone() == (498820,498820,488506,498820)
    return db


def set_digit(db, digit):
    assert digit in HEX and len(digit)==1
    db.execute(f"""create or replace temp table wanted as select * from roster where
                plot_id >= 'plot_{digit}' and plot_id < 'plot_{digit}g'""")
    members = sqlpath(ev.TRAINING / "parcel_plot_crosswalk.parquet")
    db.execute(f"create or replace temp table members as select m.plot_id,m.pin10 from {members} m semi join wanted using(plot_id)")


def write_pack(path, items, digit):
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    offsets, count, last_prefix = [], 0, -1
    with partial.open("wb") as out:
        out.write(bytes(HEADER))
        for prefix, group in groupby(items, lambda item:int(item[0][6:8],16)):
            if prefix <= last_prefix:
                raise ValueError("Unsorted pack rows")
            while len(offsets) <= prefix:
                offsets.append(out.tell())
            documents = {}
            for plot, obj in group:
                if not plot.startswith("plot_"+digit) or plot in documents:
                    raise ValueError("Invalid or duplicate pack member")
                documents[plot] = obj
            payload = json.dumps(documents, ensure_ascii=False, separators=(",",":"), allow_nan=False).encode()
            out.write(gzip.compress(payload, compresslevel=4, mtime=0))
            count += len(documents)
            last_prefix = prefix
        while len(offsets) < 257:
            offsets.append(out.tell())
        out.seek(0)
        out.write(struct.pack("<257I",*offsets))
    partial.replace(path)
    return count


def query_groups(db, query):
    for plot, rows in groupby(records(db.execute(query)), lambda row: row[0]):
        yield plot, [row[1:] for row in rows]


def base(db):
    inventory = sqlpath(ev.EXHIBIT / "plots_2025.parquet")
    # Only property street addresses may enter the exhibit.
    query=f"""with addr as (
        select m.plot_id,arg_min(a.prop_address_full,struct_pack(y:=-try_cast(a.year as int),p:=m.pin10,a:=a.prop_address_full)) addr,
              max(try_cast(a.year as int)) as address_year
        from members m join review.addresses a using(pin10) where nullif(trim(a.prop_address_full),'') is not null
        and try_cast(a.year as int) between 2010 and 2025 group by m.plot_id),
        pins as (select plot_id,list(pin10 order by pin10) pins from members group by plot_id)
        select w.plot_id,w.history,w.fixed,p.pins,a.addr,a.address_year,i.map_status,i.certificate_on_any_member
        from wanted w join pins p using(plot_id) left join addr a using(plot_id)
        left join (select * from {inventory} where state_2025='V') i using(plot_id) order by w.plot_id"""
    for plot, *row in records(db.execute(query)):
        assert STATES.fullmatch(row[0]) and row[2]
        yield plot,row


def features(db):
    fields = ["assessor_class_mode", "round(building_area_max)::bigint", "round(assessed_building_value)::bigint",
              "permit_source_coverage_current::smallint", *[f"permit_{k}_count_current::int" for k in ev.PERMITS]]
    columns = ",".join(fields)
    main = sqlpath(ev.RESEARCH/"homework_v10_full/tabular/shard=*/*.parquet")
    extra = sqlpath(ev.EXHIBIT/"features/*.parquet")
    query=f"""select * from (select f.plot_id,f.year,{columns} from read_parquet({main}) f join wanted w using(plot_id)
        where w.fixed union all select e.plot_id,e.year,{columns} from read_parquet({extra}) e
        join wanted w using(plot_id) where not w.fixed) order by plot_id,year"""
    for plot, rows in query_groups(db,query):
        if [int(r[0]) for r in rows] != list(ev.YEARS):
            raise ValueError("Incomplete model features")
        yield plot,[r[1:] for r in rows]


def geometry(db):
    annual = sqlpath(ev.TRAINING/"annual/plots_*.parquet")
    query=f"""select a.plot_id,a.year,a.geometry_year::int,a.image_geometry_basis from read_parquet({annual}) a
        semi join wanted using(plot_id) order by plot_id,year"""
    for plot, rows in query_groups(db,query):
        assert [r[0] for r in rows] == list(ev.YEARS)
        output=[]
        for year, vintage, basis in rows:
            assert vintage in ev.YEARS and basis in ("dated_parcel","dated_reference_footprint_fallback")
            if vintage != year or basis != "dated_parcel":
                output.append([year,vintage,basis])
        if output:
            yield plot,output


def cmap(db):
    sub=[]
    for year in ev.VINTAGES:
        annual=sqlpath(ev.TRAINING/f"annual/plots_{year}.parquet")
        single=sqlpath(ev.TRAINING/f"cmap/overlaps_{year}.parquet")
        multiple=sqlpath(ev.TRAINING/f"targets/combined_overlaps_{year}.parquet")
        sub.append(f"""(with points as (select a.plot_id,a.pin10,a.member_count from {annual} a semi join wanted using(plot_id)
            where a.dated_geometry_available)
            select p.plot_id,{year} as year,o.code,o.share from points p join {single} o using(pin10) where p.member_count=1
            union all select p.plot_id,{year},o.code,o.share from points p join {multiple} o using(plot_id) where p.member_count>1)""")
    query=f"""select plot_id,year,code,round(sum(share),8) as total from ({' union all '.join(sub)}) where share>0
              group by plot_id,year,code order by plot_id,year,total desc,code"""
    return query_groups(db,query)


def permits(db):
    query="""select * from (select distinct m.plot_id,cast(try_cast(p.issue_date as date) as varchar) as permit_date,
            p.permit_ as num,p.permit_type as kind,p.work_description as descr,'city' as source,'member parcel number' as match_method
        from members m join review.permit_links l using(pin10) join review.city_permits p using(id)
        where year(try_cast(p.issue_date as date)) between 2010 and 2025 union all
        select distinct m.plot_id,cast(try_cast(a.date_issued as date) as varchar),
            coalesce(nullif(a.permit_number,''),nullif(a.local_permit_number,'')),a.job_code_primary,a.work_description,
            'assessor','member parcel number' from members m join review.assessor_permits a on m.pin10=a._pin10
        where year(try_cast(a.date_issued as date)) between 2010 and 2025) order by plot_id,permit_date,num,source"""
    return query_groups(db,query)


def classes(db):
    parts=[]
    for table, kind in [("universe","u"),("characteristics","c")]:
        parts.append(f"""select distinct m.plot_id,try_cast(a.year as int) as year,a.pin,a.class,'{kind}' as source
            from members m join review.{table} a on m.pin10=a._pin10 where try_cast(a.year as int) between 2010 and 2025
            and nullif(trim(a.class),'') is not null""")
    return query_groups(db,"select * from ("+" union all ".join(parts)+") order by plot_id,year,pin,class,source")


def geographic_permits(db, path):
    source=sqlpath(path)
    return query_groups(db,f"""select distinct p.plotId plot_id,p.date,p.number,p.kind,p.description,'city',p.matchMethod
        from read_parquet({source}) p join wanted w on p.plotId=w.plot_id order by plot_id,date,number,kind""")


def public_facet(db, facet, digit, force, matched):
    target=OUTPUT/"citywide/evidence"/facet/f"{digit}.pack"
    if target.is_file() and not force:
        return
    if facet=="map-permits":
        rows=geographic_permits(db,matched)
    else:
        rows=globals()[facet](db)
    if facet in ("permits", "map-permits"):
        rows = ((plot, [(date, number, kind, public_permit_description(description), source, method)
                        for date, number, kind, description, source, method in permits])
                for plot, permits in rows)
    count=write_pack(target,rows,digit)
    if facet in ("base","features"):
        assert count == db.execute("select count(*) from wanted").fetchone()[0]
    print(f"Verified {facet}/{digit}: {count:,} plots, {target.stat().st_size:,} bytes",flush=True)


def model_year(db, year, force):
    source=sqlpath(ev.TRAINING/f"images/committed_{year}.parquet")
    path=OUTPUT/"private/model-index"/str(year)
    path.mkdir(parents=True,exist_ok=True)
    refs=set()
    for k in ["close","wide"]:
        refs.update(db.execute(f"""select distinct {k}_bucket,{k}_archive_object,{k}_generation from {source}
                  semi join roster using(plot_id)""").fetchall())
    archives=sorted(refs)
    lookup={tuple(row):i for i,row in enumerate(archives)}
    (path/"archives.json").write_text(json.dumps(archives,separators=(",",":")),encoding="utf8")
    fields=[]
    for k in ["close","wide"]:
        fields += [k+"_"+s for s in ["bucket","archive_object","generation","member","image_sha256","available"]]
    fields += ["wide_mask_member","wide_mask_sha256"]
    # The source parquet is physically sorted by plot ID. Bounded 1/16 slices avoid
    # sorting (or materializing) 500,000 wide string rows in constrained environments.
    for digit in HEX:
        target=path/f"{digit}.pack"
        if target.is_file() and not force:
            continue
        set_digit(db,digit)
        query=f"select i.plot_id,{','.join(fields)} from {source} i semi join wanted using(plot_id) order by i.plot_id"
        def items():
            for plot,*row in records(db.execute(query)):
                packed=[]
                for i in (0,6):
                    if row[i+5] is not True or not re.fullmatch(r"[0-9a-f]{64}",row[i+4]):
                        raise ValueError("Source image has no verified archive receipt")
                    packed.extend([lookup[tuple(row[i:i+3])],row[i+3],row[i+4]])
                if not row[12] or not re.fullmatch(r"[0-9a-f]{64}",row[13]):
                    raise ValueError("Missing corresponding outline mask receipt")
                yield plot,[*packed,*row[12:]]
        count=write_pack(target,items(),digit)
        assert count==db.execute("select count(*) from wanted").fetchone()[0]
    print(f"Verified paired model image and outline index for all 498,820 plots in {year}",flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase",choices=[*FACETS,"model","map-permits"])
    parser.add_argument("--digits", default=HEX)
    parser.add_argument("--years",type=int,nargs="+",default=list(ev.YEARS))
    parser.add_argument("--matched",type=Path,default=ev.ROOT/"tmp/atlas-citywide-geography/permit-links.parquet")
    parser.add_argument("--output",type=Path)
    parser.add_argument("--force",action="store_true")
    args=parser.parse_args()
    global OUTPUT
    if args.output:
        OUTPUT=args.output.resolve()
    db=db_for_build()
    if args.phase=="model":
        for year in args.years:
            assert year in ev.YEARS
            model_year(db,year,args.force)
        return
    if args.phase=="base":
        codes=json.loads((ev.ROOT/"config/cmap_review_codebook_v1.json").read_bytes())["codes"]
        classes=json.loads((ev.ROOT/"config/assessor_class_descriptions.json").read_bytes())["entries"]
        dest=OUTPUT/"citywide/evidence"
        dest.mkdir(parents=True,exist_ok=True)
        (dest/"codebook.json").write_text(json.dumps(dict(cmap={k:v[0] for k,v in codes.items()},
             classes={k:v["description"] for k,v in classes.items()},owners=ev.OWNERS,permits=list(ev.PERMITS.values())),
             separators=(",",":"),ensure_ascii=False),encoding="utf8")
    for digit in args.digits:
        set_digit(db,digit)
        public_facet(db,args.phase,digit,args.force,args.matched)


if __name__=="__main__":
    main()
