"""Attach dated Cook County assessor accounts to the fixed, retired V12 site footprints."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data/interim/research"
AUDIT = ROOT / "output/parcel-footprint-audit-20261213"
DEST = DATA / "physical_site_assessor_v1/site_assessor.duckdb"


def checksum(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def build():
    inputs = {
        "links": AUDIT / "same_year_candidate_records.parquet",
        "coverage": AUDIT / "same_year_site_coverage.parquet",
        "footprints": DATA / "cmap_training_sample_v1/reference_footprints.parquet",
        "dictionary": DATA / "cmap_training_sample_v1/class_dictionary.parquet",
        "catalog": DATA / "plot_year_review_v1/catalog.duckdb",
    }
    DEST.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=DEST.parent) as directory:
        target = Path(directory) / DEST.name
        with duckdb.connect(str(target), config={"threads":2,"memory_limit":"900MB"}) as con:
            for name in ("links","coverage","footprints","dictionary"):
                con.read_parquet(str(inputs[name])).create_view(name)
            catalog_path = inputs["catalog"].as_posix().replace("'", "''")
            con.execute(f"ATTACH '{catalog_path}' AS county (READ_ONLY)")
            con.execute("""
                CREATE TEMP TABLE wanted AS SELECT DISTINCT pin10, year FROM links;
                CREATE TABLE assessor_classes AS SELECT * FROM dictionary;
                CREATE TABLE accounts AS
                WITH u AS (
                    SELECT w.*,r._pin14 AS pin14,r.class AS class_code,r._raw_file AS class_source,
                           r._source_row AS class_source_row
                    FROM wanted w JOIN county.universe r ON r._pin10=w.pin10 AND r._year_parsed=w.year
                ), v AS (
                    SELECT w.*,r._pin14 AS pin14,try_cast(r.certified_bldg AS DOUBLE) AS building_value,
                           try_cast(r.certified_land AS DOUBLE) AS land_value,r._raw_file AS value_source,
                           r._source_row AS value_source_row
                    FROM wanted w JOIN county."values" r ON r._pin10=w.pin10 AND r._year_parsed=w.year
                )
                SELECT * FROM u FULL JOIN v USING (pin10,year,pin14) ORDER BY pin10,year,pin14;
                CREATE TABLE building_cards AS
                SELECT w.*,r._pin14 AS pin14,r.card,r.class AS class_code,
                       try_cast(r.char_bldg_sf AS DOUBLE) AS building_sqft,try_cast(r.char_yrblt AS INTEGER) AS year_built,
                       try_cast(r.char_apts AS INTEGER) AS apartments,r.tieback_key_pin,r.card_proration_rate,
                       r._raw_file AS source_file,r._source_row AS source_row
                FROM wanted w JOIN county.characteristics r ON r._pin10=w.pin10 AND r._year_parsed=w.year
                ORDER BY pin10,year,pin14,card;
                CREATE TABLE site_pin_year AS
                WITH a AS (
                    SELECT pin10,year,count(*) AS accounts,
                           string_agg(DISTINCT class_code, '|' ORDER BY class_code) AS class_codes,
                           CASE WHEN count(d.family)=count(*) AND count(DISTINCT d.family)=1 THEN min(d.family) END AS family,
                           max(building_value) AS max_building_value,count(building_value)=count(*) AS all_values_present
                    FROM accounts LEFT JOIN assessor_classes d ON d.code=class_code GROUP BY 1,2
                ), b AS (
                    SELECT pin10,year,count(*) AS cards,max(building_sqft) FILTER (WHERE building_sqft>0) AS largest_card_sqft,
                           max(year_built) FILTER (WHERE year_built BETWEEN 1600 AND year) AS newest_year_built
                    FROM building_cards GROUP BY 1,2
                )
                SELECT l.plot_id,l.year,l.pin10,l.former_share,l.candidate_share,a.class_codes,a.family,
                       coalesce(a.accounts,0) AS accounts,a.max_building_value,a.all_values_present,
                       coalesce(b.cards,0) AS cards,b.largest_card_sqft,b.newest_year_built
                FROM links l LEFT JOIN a USING(pin10,year) LEFT JOIN b USING(pin10,year)
                ORDER BY plot_id,year,former_share DESC,pin10;
                CREATE TEMP TABLE site_stats AS
                SELECT c.plot_id,c.year,cast(f.geometry_year AS INTEGER) AS footprint_year,f.geometry_sha256 AS footprint_sha256,
                       c.union_share,count(p.pin10) AS mapped_pins,
                       coalesce(count_if(p.class_codes IS NOT NULL OR p.max_building_value IS NOT NULL OR p.cards>0),0) AS pins_with_records,
                       (c.all_inside IS TRUE AND count(p.pin10)>0 AND
                        bool_and(p.class_codes IS NOT NULL AND p.max_building_value IS NOT NULL)) AS complete,
                       sum(p.former_share) AS area_sum,
                       sum(CASE WHEN p.family='residential' THEN p.former_share ELSE 0 END) AS residential_weight,
                       sum(CASE WHEN p.family='vacant' THEN p.former_share ELSE 0 END) AS vacant_weight,
                       sum(CASE WHEN p.family IS NOT NULL THEN p.former_share ELSE 0 END) AS known_weight,
                       CASE WHEN max(p.max_building_value)>0 THEN true
                            WHEN bool_and(p.all_values_present) THEN false END AS positive_building_value,
                       max(p.largest_card_sqft) AS largest_card_sqft,max(p.newest_year_built) AS newest_year_built
                FROM coverage c JOIN footprints f USING(plot_id) LEFT JOIN site_pin_year p USING(plot_id,year)
                GROUP BY c.plot_id,c.year,f.geometry_year,f.geometry_sha256,c.union_share,c.all_inside;
                CREATE TABLE site_year AS
                WITH shared_pins AS (
                    SELECT p.pin10,p.year FROM site_pin_year p JOIN site_stats s USING(plot_id,year)
                    WHERE s.complete GROUP BY 1,2 HAVING count(DISTINCT p.plot_id)>1
                ), shared_sites AS (
                    SELECT DISTINCT p.plot_id,p.year FROM shared_pins JOIN site_pin_year p USING(pin10,year)
                ), scored AS (
                    SELECT s.*,CASE WHEN s.mapped_pins=0 THEN 'no_overlap'
                           WHEN s.pins_with_records=0 THEN 'no_records'
                           WHEN s.complete AND h.plot_id IS NULL THEN 'matched'
                           ELSE 'overlap_only' END AS match_status
                    FROM site_stats s LEFT JOIN shared_sites h USING(plot_id,year)
                )
                SELECT plot_id,year,footprint_year,footprint_sha256,union_share,mapped_pins,pins_with_records,match_status,
                       CASE WHEN match_status='matched' THEN residential_weight/area_sum*least(1,union_share) END AS residential_class_area_share,
                       CASE WHEN match_status='matched' THEN vacant_weight/area_sum*least(1,union_share) END AS vacant_class_area_share,
                       CASE WHEN match_status='matched' THEN known_weight/area_sum*least(1,union_share) END AS unambiguous_class_family_area_share,
                       CASE WHEN match_status='matched' THEN positive_building_value END AS any_positive_building_value,
                       CASE WHEN match_status='matched' THEN largest_card_sqft END AS largest_card_sqft,
                       CASE WHEN match_status='matched' THEN newest_year_built END AS newest_year_built
                FROM scored ORDER BY plot_id,year;
            """)
            for table, keys in (("accounts","year,pin14"),("site_pin_year","plot_id,year,pin10"),("site_year","plot_id,year")):
                if con.sql(f"SELECT count(*)<>count(DISTINCT ({keys})) FROM {table}").fetchone()[0]:
                    raise ValueError(f"Duplicate annual records in {table}")
            if con.sql("SELECT count(*) FROM site_year").fetchone()!=con.sql("SELECT count(*) FROM coverage").fetchone():
                raise ValueError("Site-year attachment lost a source footprint")
            manifest = dict(version=1, created_utc=datetime.now(timezone.utc).isoformat(),
                            inputs={k:{"path":v.relative_to(ROOT).as_posix(),"sha256":checksum(v)} for k,v in inputs.items()},
                            method="Same-year ground-PIN polygons intersect the last dated site. Retain intersections of at least 1 sq ft and 1% of the site. Matched requires 95% site coverage, 95% containment of every retained parcel, at most 1% overlapping area, a class and certified building value for every retained PIN, and no PIN shared by two otherwise qualifying retired sites that year. Class shares weight unambiguous assessor families by intersection area, normalized to the union coverage. All account values refer to the whole tax account.")
            con.execute("CREATE TABLE release AS SELECT ? AS manifest", [json.dumps(manifest)])
            print(con.sql("SELECT match_status,count(*) AS site_years FROM site_year GROUP BY 1 ORDER BY 1").fetchall())
        target.replace(DEST)
    print(DEST)


if __name__ == "__main__":
    build()
