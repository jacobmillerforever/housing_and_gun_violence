from contextlib import ExitStack, closing
import hashlib
import io
from pathlib import Path
import json
import sqlite3
import sys
from types import SimpleNamespace
import zipfile

import numpy as np
import pandas as pd
from PIL import Image
import pyarrow as pa
import pyarrow.parquet as pq
from pyproj import Transformer
import pytest
import shapely

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "model"))
import boundaries
import imagery
from tensors import BlobReader


def test_prepare_new_geometry_matches_released_extents_and_hash(tmp_path):
    original = Path(__file__).resolve().parents[1] / "model/example/geometry/year_2023.parquet"
    expected = pd.read_parquet(original)
    layer = tmp_path / "bounds.parquet"
    expected[["plot_id", "geometry_wkb"]].to_parquet(layer, index=False)
    with pytest.raises(ValueError, match="--crs"):
        boundaries.prepare(layer, tmp_path / "result", 2023)
    result = boundaries.prepare(layer, tmp_path / "result", 2023, crs="EPSG:3435")
    actual = pd.read_parquet(result)
    for key in ["image_id", "geometry_sha256", "geometry_wkb", "geometry_year", "image_geometry_basis",
                "xmin", "ymin", "xmax", "ymax", "wide_left", "wide_bottom", "wide_side"]:
        assert actual.at[0, key] == expected.at[0, key]
    with pytest.raises(FileExistsError):
        boundaries.prepare(layer, tmp_path / "result", 2023, crs="EPSG:3435")
    # GeoParquet with its default CRS84, plus a plot without a dated footprint.
    xy = Transformer.from_crs(3435, 4326, always_xy=True)
    poly = shapely.from_wkb(actual.at[0, "geometry_wkb"])
    ll = shapely.transform(poly, lambda coords: np.column_stack(xy.transform(*coords.T)))
    table = pa.table({"plot_id":["one","missing"], "geometry":[shapely.to_wkb(ll),None]})
    geo = {"primary_column":"geometry","columns":{"geometry":{"encoding":"WKB"}}}
    pq.write_table(table.replace_schema_metadata({b"geo":json.dumps(geo).encode()}), layer)
    result = boundaries.prepare(layer, tmp_path / "next", 2026)
    output = pd.read_parquet(result)
    assert output.wide_side.iloc[0] == actual.wide_side.iloc[0]
    assert shapely.hausdorff_distance(poly,shapely.from_wkb(output.geometry_wkb.iloc[0])) < .001
    assert pd.isna(output.geometry_sha256.iloc[1]) and pd.isna(output.wide_side.iloc[1])


def archive(payloads):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as output:
        for name, payload in payloads.items():
            output.writestr(name, payload)
    stream.seek(0)
    return stream


def test_source_tile_drive_county_and_local(monkeypatch, tmp_path):
    pixels = np.tile(np.arange(2048, dtype=np.uint8), (2048, 1))
    with io.BytesIO() as target:
        Image.fromarray(pixels).convert("RGB").save(target, format="JPEG")
        payload = target.getvalue()
    checksum = imagery.digest(payload)
    key = "2026/1100_2000.jpg"
    index = tmp_path / "tiles.parquet"
    pd.DataFrame([dict(key=key, member="source/tiles/"+key, drive_id="sample",
        archive_bytes=100, sha256=checksum)]).to_parquet(index)
    calls = []
    monkeypatch.setattr(imagery, "drive_session", lambda auth: imagery.requests.Session())
    monkeypatch.setattr(imagery, "RemoteZip", lambda *_: archive({"source/tiles/"+key:payload}))
    monkeypatch.setattr(imagery, "county_tile", lambda *args: calls.append(args[1:]) or payload)
    for source in ("drive", "county"):
        args = SimpleNamespace(source=source, output=tmp_path / source, tile_root=None,
                               drive_index=index, county_fallback=False, drive_auth="adc")
        with ExitStack() as stack:
            tiles = imagery.TileSource(args, stack.enter_context(closing(imagery.ArchivePool())), stack)
            target = tiles.tile(2026, 1100, 2000)
            assert target.read_bytes() == payload
            assert tiles.tile(2026, 1100, 2000) == target
            if source == "drive":
                with pytest.raises(ValueError, match="absent from the Drive index"):
                    tiles.tile(2026, 1101, 2000)
    assert calls == [(2026, 1100, 2000)]


def test_gcs_members_index_and_local_encoder_handoff(monkeypatch, tmp_path):
    release = tmp_path / "release/images"
    release.mkdir(parents=True)
    year = 2014
    row = dict(year=year, plot_id="A", geometry_sha256="geometry",
               close_available=True, wide_available=True)
    payloads = {}
    for view in imagery.VIEWS:
        row.update({view+"_archive_object":"source.zip", view+"_bucket":"old", view+"_generation":"10"})
        for field, member in [("image", "member"), ("mask", "mask_member")]:
            name = view+"_"+field
            payloads[name] = name.encode()
            row[view+"_"+member] = name
            row[name+"_sha256"] = imagery.digest(payloads[name])
    pd.DataFrame([row]).to_parquet(release/f"year_{year}.parquet")
    args = SimpleNamespace(source="gcs", output=tmp_path/"output", release=release.parent, new_vintage=False, plot=None)
    class Cloud:
        def __init__(self, bucket):
            self.bucket = bucket
            self.session = imagery.requests.Session()
        def metadata(self, name):
            return {"generation":"20"}
    reads = []
    def remote(cloud, name, generation):
        reads.append((cloud.bucket, name, generation))
        return archive(payloads)
    monkeypatch.setattr(imagery, "GCSZip", remote)
    monkeypatch.setattr(imagery, "Cloud", Cloud)
    with ExitStack() as stack:
        source = imagery.GcsCrops("gs://shared/a", stack.enter_context(closing(imagery.ArchivePool())), stack)
        imagery.restore_year(args, year, source)
        imagery.restore_year(args, year, source)
        assert reads == [("shared","a/source.zip","20")]
    with closing(sqlite3.connect(args.output/f"year_{year}.sqlite3")) as db:
        reader = BlobReader(db, {"close_image":row["close_image_sha256"]})
        assert reader.read("close_image") == payloads["close_image"]
        assert db.execute("SELECT count(*) FROM plots").fetchone() == (1,)
    row["close_image_sha256"] = hashlib.sha256(b"changed").hexdigest()
    pd.DataFrame([row]).to_parquet(release/f"year_{year}.parquet")
    with pytest.raises(ValueError, match="differs from inputs"):
        imagery.restore_year(args, year, None)
