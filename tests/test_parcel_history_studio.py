"""History displays must preserve missingness, model identity, and portable exports."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import io
import json
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from PIL import Image

from chicago_infill.parcel_history_studio import (
    HistoryStudio, STATES, COLORS, YEARS, compact_records, make_studio_server,
    offline_page, render_frame, cmap_observation, cmap_text,
    model_cell,
)

PID = "plot_" + "a"*20


def history():
    return dict(plot=dict(plot_id=PID, address="123 S EXAMPLE ST", community_area="Near West Side",
                         member_pins=["1234567890"]),
        years=[dict(compact_records({"year":y}), cmap={"status":"no_inventory_year"}, images={}) for y in YEARS],
        models=[dict(id="first", label="First model", history=["V"]*8+["R"]*8)],
        states=STATES, colors=COLORS, methodology=["No carry forward"], source_versions={},
        cmap_source="fixture", outside_window_permits={})


def options():
    return dict(plot_id=PID, view="wide", models=["first"], duration=500, note="Inspect the gap.", outline=True)


def test_distinct_classes_and_permit_sources_are_preserved():
    a=compact_records(dict(year=2012, universe=[{"class":"100","pin":"1234"}],
        characteristics=[{"class":"203","pin":"1234"}],
        city_permits=[{"permit_":"10","issue_date":"2012-04-01","work_description":"New home"}],
        assessor_permits=[{"permit_number":"10","date_issued":"2012-04-01","work_description":"New home"}]))
    assert [c["code"] for c in a["classes"]]==["100","203"]
    assert [p["source"] for p in a["permits"]]==["city","assessor"]
    assert compact_records({"year":2013})["classes"]==[]
    assert compact_records({"year":2013})["acquisition_date"] is None


def test_zero_filled_cmap_join_is_not_nonvacant_observation():
    unmatched=cmap_observation(dict(coverage_share=0,vacant_share=0,unknown_share=0),2010)
    assert unmatched["status"]=="no_spatial_match"
    assert "0%" not in cmap_text(unmatched)
    partial=cmap_observation(dict(coverage_share=.5,vacant_share=0,unknown_share=0),2015)
    assert partial["status"]=="incomplete_spatial_match"
    valid=cmap_observation(dict(coverage_share=1,vacant_share=0,unknown_share=0),2020)
    assert valid["status"]=="observed" and cmap_text(valid).startswith("0%")
    assert cmap_observation(None,2018)["status"]=="inventory_not_available"
    assert cmap_observation(None,2019)["status"]=="no_inventory_year"


def test_models_use_raw_history_and_do_not_fill_unscored_years(tmp_path):
    pq.write_table(pa.Table.from_pylist([dict(plot_id=PID,replacement_history="?V"+"R"*14,
        replacement_effective_history="V"*16)]),tmp_path/"history.parquet")
    pq.write_table(pa.Table.from_pylist([dict(plot_id=PID,year=2013,predicted_state="Y")]),tmp_path/"annual.parquet")
    studio=HistoryStudio.__new__(HistoryStudio);studio.root=tmp_path
    studio.specs=[dict(id="old",path="history.parquet",column="replacement_history"),
                  dict(id="new",path="annual.parquet",column="predicted_state")]
    old,new=studio.models(PID)
    assert old["history"]==list("?V"+"R"*14)
    assert new["history"][3]=="Y" and new["history"].count("?")==15
    assert new["available_years"]==1
    assert studio.models("plot_"+"b"*20)[0]["status"]=="parcel_not_in_saved_output"


def test_binary_scores_and_cmap_predictions_keep_their_original_targets(tmp_path):
    pq.write_table(pa.Table.from_pylist([
        dict(plot_id=PID,year=2010,p_vacant=.02,model_cmap_target="1111",code="4110"),
        dict(plot_id=PID,year=2011,p_vacant=.98,model_cmap_target="4110",code="1111"),
        dict(plot_id=PID,year=2012,p_vacant=None,model_cmap_target=None,code="1111"),
    ]),tmp_path/"scores.parquet")
    s=HistoryStudio.__new__(HistoryStudio);s.root=tmp_path
    s.codebook={"1111":["Residential land"],"4110":["Vacant land"]}
    s.specs=[dict(id="image_binary",kind="binary",path="scores.parquet",column="p_vacant"),
             dict(id="cmap_model",kind="cmap",path="scores.parquet",column="model_cmap_target")]
    binary,cmap=s.models(PID)
    assert binary["history"][:3]==["0","1","?"]
    assert binary["values"][:3]==[.02,.98,None]
    assert model_cell(binary,0)[1]=="Not vacant · 2.0%"
    assert cmap["history"][:3]==["1111","4110","?"]
    assert model_cell(cmap,0)[1]=="1111 · Residential land"
    assert binary["available_years"]==cmap["available_years"]==2


def test_all_missing_export_keeps_16_distinct_year_frames_and_reports_gaps(tmp_path):
    studio=HistoryStudio.__new__(HistoryStudio);studio.root=tmp_path
    studio.export_directory = tmp_path / "runs/parcel-viewer"
    studio.history=lambda _:history()
    def missing(*_): raise ValueError("No image in archive")
    studio.image=missing
    job={"id":"fixture"};studio.export(job,options())
    assert job["status"]=="complete" and len(job["missing_images"])==16
    directory=Path(job["directory"])
    assert directory.parent == studio.export_directory
    with Image.open(next(directory.glob("*.gif"))) as gif:
        assert gif.n_frames==16
        assert gif.info["duration"]==500 and gif.info["loop"]==0
    manifest=json.loads(next(directory.glob("*.json")).read_text())
    assert manifest["presentation"]["view"]=="wide"
    assert manifest["presentation"]["models"]==["first"]
    page=next(directory.glob("*.html")).read_text(encoding="utf-8")
    assert page.count("data:image/jpeg;base64,")==16
    assert "123 S EXAMPLE ST" in page and "Near West Side" in page and "1234567890" in page
    assert "fetch(" not in page and '<script src=' not in page


def test_offline_json_cannot_escape_script_and_long_titles_render():
    h=history();h["plot"]["address"]="A very long combined parcel address "*10
    o=options();o["note"]="</script><script>alert(1)</script>"
    frame=render_frame(h,0,o)
    page=offline_page(h,[frame],o,[])
    assert o["note"] not in page
    assert "\\u003c/script>" in page
    assert frame.width==1440


def test_export_rejects_unknown_models_and_unbounded_duration():
    s=HistoryStudio.__new__(HistoryStudio);s.specs=[{"id":"first"}]
    assert s.options(options())["duration"]==500
    for change in ({"models":["invented"]},{"duration":0},{"duration":True},
                   {"plot_id":"../../other"},{"view":"arbitrary"},{"note":"a"*221}):
        with pytest.raises(ValueError):s.options({**options(),**change})


def test_local_server_rejects_foreign_origin_and_path_escape(tmp_path):
    s=HistoryStudio.__new__(HistoryStudio);s.root=tmp_path;s.token="test";s.specs=[];s.jobs={}
    s.export_directory = tmp_path / "runs/parcel-viewer"
    server=make_studio_server(s,0)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    base=f"http://127.0.0.1:{server.server_port}"
    try:
        assert json.load(urlopen(base+"/health"))["app"]=="parcel-history-studio-v1"
        with pytest.raises(HTTPError) as exc:urlopen(Request(base+"/api/state",headers={"Origin":"https://example.org"}))
        assert exc.value.code==403
        with pytest.raises(HTTPError) as exc:urlopen(base+"/exports/../../../outside.txt")
        assert exc.value.code==404
        with pytest.raises(HTTPError) as exc:urlopen(Request(base+"/api/export",data=b"{}",method="POST"))
        assert exc.value.code==403
    finally:
        server.shutdown();server.server_close();thread.join()
