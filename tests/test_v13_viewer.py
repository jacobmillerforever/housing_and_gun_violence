"""A studio release cannot borrow old parcels, scores, photographs or observations."""
import hashlib
import json
from pathlib import Path
import sys

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from chicago_infill.parcel_history_studio import YEARS
from chicago_infill.v13_history_studio import V13Studio

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from v13_viewer import prepare_search


PID = "plot_" + "a" * 20
OUTSIDE = "plot_" + "b" * 20


def write(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(records), path)


@pytest.fixture
def studio(tmp_path):
    release = tmp_path / "data/site-state/v13"
    inputs = release / "inputs"
    (inputs / "cmap").mkdir(parents=True)
    (inputs / "cmap/codebook.json").write_text(json.dumps({"codes": {"4110": ["Residential vacant"]}}))
    (release / "manifest.json").write_text("{}")
    # Bad snapshots would raise during historical model discovery or evidence loading.
    prior = tmp_path / "data/interim/research/older"
    prior.mkdir(parents=True)
    (prior / "EVIDENCE_READY.json").write_text("invalid")
    write(tmp_path / "output/site-state-v12/parcel_histories_2010_2025.parquet",
          [dict(plot_id=PID, replacement_history="V" * 16)])
    write(inputs / "plots.parquet", [dict(plot_id=PID, in_paper=False, member_pins=["1111111111"])])
    write(inputs / "cmap.parquet", [dict(plot_id=PID, year=2023, major_code="4110", coverage_share=1.,
                                         unknown_share=0., housing_share=0., vacant_share=1.)])
    write(inputs / "reference_footprints.parquet", [dict(plot_id=PID, geometry_wkb=None)])
    write(release / "labels/labels.parquet",
          [dict(plot_id=PID, year=2025, site_state="R", supervised=True, tabular_split="test")])
    with duckdb.connect(str(inputs / "catalog.duckdb")) as db:
        db.execute("""
            CREATE TABLE addresses AS SELECT * FROM (VALUES
            ('1111111111',2022,'OLD ADDRESS'), ('1111111111',2025,'NEW ADDRESS'),
            ('1111111111',2026,'FUTURE ADDRESS'), ('2222222222',2025,'OUTSIDE ADDRESS'))
            t(_pin10, _year_parsed, prop_address_full);
            CREATE TABLE universe AS SELECT '1111111111' _pin10,'11111111110000' pin,'2024' AS year,'203' AS class;
            CREATE TABLE characteristics AS FROM universe WHERE false;
            CREATE TABLE city_permits(id VARCHAR,permit_ VARCHAR,issue_date VARCHAR,permit_type VARCHAR,
                permit_status VARCHAR, work_description VARCHAR,pin_list VARCHAR,_raw_file VARCHAR,_source_row INT);
            CREATE TABLE permit_links(id VARCHAR,pin10 VARCHAR);
            CREATE TABLE assessor_permits(pin VARCHAR,_pin10 VARCHAR,date_issued VARCHAR,permit_number VARCHAR,
                local_permit_number VARCHAR,status VARCHAR,job_code_primary VARCHAR,
                work_description VARCHAR,_raw_file VARCHAR,_source_row INT);
            INSERT INTO permit_links VALUES ('1','1111111111');
            INSERT INTO city_permits VALUES ('1','123','2025-03-01','Build','','Work','1111111111','city',7)
        """)
    with duckdb.connect(str(inputs / "physical_assessor.duckdb")) as db:
        db.execute("""
            CREATE TABLE site_year(plot_id VARCHAR,year INT,match_status VARCHAR);
            CREATE TABLE site_pin_year(plot_id VARCHAR,year INT,pin10 VARCHAR,class_codes VARCHAR);
        """)
        for year, status in [(2022, "overlap_only"), (2023, "matched")]:
            db.execute("INSERT INTO site_year VALUES (?,?,?)", [PID, year, status])
            db.execute("INSERT INTO site_pin_year VALUES (?,?,'3333333333','100')", [PID, year])
    prepare_search(release)
    content = b"indexed bytes"
    checksum = hashlib.sha256(content).hexdigest()
    cached = release / "images/cache" / checksum[:2] / checksum
    cached.parent.mkdir(parents=True)
    cached.write_bytes(content)
    for year in YEARS:
        write(inputs / f"annual/plots_{year}.parquet", [dict(plot_id=PID, year=year, geometry_year=year,
              imagery_acquisition_date=None, imagery_date_precision="service_year_only")])
        photo = dict(year=year, wide_available=True, wide_bucket="bucket", wide_generation="11",
                     wide_member="indexed.jpg", wide_archive_object="bytes.zip", wide_image_sha256=checksum)
        write(release / f"images/committed_{year}.parquet",
              [dict(plot_id=PID, **photo), dict(plot_id=OUTSIDE, **photo)])
    viewer = V13Studio(tmp_path, release)
    try:
        yield viewer
    finally:
        viewer.executor.shutdown()


def test_new_roster_is_searchable_and_labels_remain_separate(studio):
    assert studio.search("NEW ADD")["items"][0]["plot_id"] == PID
    assert studio.search("11111111110000")["items"][0]["in_paper"] is False
    assert studio.search("OLD")["items"] == studio.search("OUTSIDE")["items"] == []
    history = studio.history(PID)
    assert history["models"] == []
    assert history["years"][-1]["human_label"]["site_state"] == "R"
    assert "human_label" not in history["years"][0]
    assert history["years"][-1]["permits"][0]["number"] == "123"
    assert history["years"][-2]["classes"][0]["code"] == "203"
    assert history["years"][-3]["classes"][0]["source"] == "physical match"
    assert history["years"][-4]["classes"] == []
    assert history["years"][-3]["cmap"]["vacant_share"] == 1.
    assert history["years"][-1]["cmap"]["status"] == "no_inventory_year"
    assert studio.image(PID, 2020, "wide") == b"indexed bytes"
    with pytest.raises(ValueError, match="outside"):
        studio.image(OUTSIDE, 2020, "wide")
    with pytest.raises(ValueError, match="outside"):
        studio.history(OUTSIDE)


def test_score_publication_invalidates_the_open_studio(studio):
    studio.check_release()
    (studio.release / "scores.json").write_text("{}")
    with pytest.raises(ValueError, match="Restart"):
        studio.check_release()
    scores = studio.root / "output/v13/predictions.parquet"
    write(scores, [dict(plot_id=PID, year=y, predicted_state="C") for y in YEARS])
    scored = V13Studio(studio.root, studio.release, scores)
    try:
        assert scored.models(PID)[0]["history"] == list("C" * 16)
        assert scored.identity != studio.identity
    finally:
        scored.executor.shutdown()
