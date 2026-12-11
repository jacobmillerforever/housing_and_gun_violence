"""Prepare the dated county photographs and verified V12 close inputs for the pilot.

Run with the study's Python environment after building the pilot plot list.
The two larger source stores stay private. Only display photographs, matched
model inputs and map metadata are written to the deployable directory.
"""

import argparse
import csv
import gzip
import hashlib
import io
import json
import sys
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import shapely
from PIL import Image, ImageDraw
from pyproj import Transformer


SITE = Path(__file__).resolve().parent
ROOT = SITE.parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]
from cmap_training_image_worker import encode
from chicago_infill.parcel_images import masked_input, render_chip, tile_indices

DIST = SITE / "dist"
OUTPUT = DIST / "pilot/media"
TABLES = ROOT / "data/interim/research/cmap_training_sample_v1"
TILES = ROOT / "data/raw/residential-plots-v1/tiles"
PAPER = ROOT / "paper/replication/data"
GROUP = "170314207003"
CFG = json.loads((ROOT / "config/parcel_image_dataset.json").read_text())
MERCATOR = Transformer.from_crs(4326, 3857, always_xy=True)
WGS84 = Transformer.from_crs(3857, 4326, always_xy=True)
STATE_PLANE = Transformer.from_crs(3857, 3435, always_xy=True)
TO_GEO = Transformer.from_crs(3435, 4326, always_xy=True)
YEAR_COLUMNS = ["plot_id", "geometry_wkb", "geometry_sha256", "geometry_year",
                "image_geometry_basis", "xmin", "ymin", "xmax", "ymax"]


def digest(content):
    return hashlib.sha256(content).hexdigest()


def tile(year, xy, source_hashes=None):
    x, y = xy
    path = TILES / str(year) / f"{x}_{y}.jpg"
    receipt = json.loads(path.with_suffix(".jpg.request.json").read_text())
    request = receipt["request"]
    params = request["params"]
    expected = [x * 1024, y * 1024, (x + 1) * 1024, (y + 1) * 1024]
    content = path.read_bytes()
    if (str(year) + "/ImageServer/exportImage" not in request["url"]
            or int(params["bboxSR"]) != 3435 or int(params["imageSR"]) != 3435
            or [float(s) for s in params["bbox"].split(",")] != expected
            or digest(content) != receipt["sha256"]):
        raise ValueError(f"Source tile receipt disagrees for {year} {x}_{y}")
    if source_hashes is not None:
        source_hashes[path.name] = receipt["sha256"]
    with Image.open(io.BytesIO(content)) as source:
        if source.size != (2048, 2048):
            raise ValueError(f"Unexpected pixel dimensions for {year} {x}_{y}")
        return source.convert("RGB")


def group_bounds():
    with (PAPER / "block_group_maps.csv").open(newline="", encoding="utf8") as f:
        row = next(r for r in csv.DictReader(f) if r["group"] == GROUP)
    shape = shapely.from_wkt(row["city_wkt"])
    bounds = shapely.transform(shape, TO_GEO.transform, interleaved=False).bounds
    return [round(v, 6) for v in bounds]


def plot_ids():
    # The pilot export includes the fixed paper cohort and considered supplemental plots.
    release = DIST / "pilot/plots.json"
    if release.exists():
        data = json.loads(release.read_text(encoding="utf8"))
    else:
        with gzip.open(DIST / f"data/groups/{GROUP}.json.gz", "rt", encoding="utf8") as f:
            data = json.load(f)
    ids = [row[0] for row in data["rows"]]
    if len(ids) != len(set(ids)) or not ids:
        raise ValueError("Expected unique pilot plot IDs")
    return ids


def overview(year):
    west, south, east, north = MERCATOR.transform_bounds(*group_bounds())
    cx, cy = (west + east) / 2, (south + north) / 2
    width, height = east - west, north - south
    # The contiguous source tile envelope continues farther north than south.
    cy += .17 * height
    mw, mh = 2.8 * width, 1.4 * height
    left, top = cx - mw / 2, cy + mh / 2
    bounds = (left, top - mh, left + mw, top)
    state_bounds = STATE_PLANE.transform_bounds(*bounds)
    coords = tile_indices(state_bounds, 1024)
    lft = min(x for x, _ in coords) * 1024
    high = (max(y for _, y in coords) + 1) * 1024
    src_w = (max(x for x, _ in coords) + 1) * 1024 - lft
    src_h = high - min(y for _, y in coords) * 1024
    mosaic = Image.new("RGB", (src_w * 2, src_h * 2))
    source_hashes = {}
    for x, y in coords:
        with tile(year, (x, y), source_hashes) as image:
            mosaic.paste(image, ((x * 1024 - lft) * 2, (high - (y + 1) * 1024) * 2))
    cols = 1600
    rows = round(cols * mh / mw)

    def native(u, v):
        x, y = STATE_PLANE.transform(left + u * mw / cols, top - v * mh / rows)
        return np.array([(x - lft) * 2, (high - y) * 2])

    # Reproject with small bilinear quadrilaterals. Check the interpolation
    # against the coordinate transform inside every cell, in source pixels.
    mesh = []
    err = 0
    for v0 in range(0, rows, 128):
        for u0 in range(0, cols, 128):
            u1, v1 = min(u0+128, cols), min(v0+128, rows)
            nw, sw, se, ne = [native(u, v) for u, v in ((u0,v0),(u0,v1),(u1,v1),(u1,v0))]
            mesh.append(((u0,v0,u1,v1), tuple(np.concatenate((nw,sw,se,ne)))))
            for a in (.25, .5, .75):
                for b in (.25, .5, .75):
                    sampled = native(u0 + (u1-u0)*a, v0 + (v1-v0)*b)
                    interpolated = (1-b)*((1-a)*nw + a*ne) + b*((1-a)*sw + a*se)
                    err = max(err, np.linalg.norm(sampled - interpolated))
    if err > .1:
        raise ValueError(f"Aerial reprojection error {err:.3f} source pixels")
    image_path = OUTPUT / f"group-{year}.webp"
    preview_path = OUTPUT / f"group-{year}-preview.webp"
    with mosaic.transform((cols, rows), Image.Transform.MESH, mesh,
                          resample=Image.Resampling.BICUBIC) as aerial:
        aerial.save(image_path, quality=73, method=6)
        # Small first-paint image with precisely the same geographic extent.
        with aerial.resize((720, round(rows * 720 / cols)), Image.Resampling.LANCZOS) as preview:
            preview.save(preview_path, quality=66, method=5)
        # Use the group center and enough surrounding parcels to show the street grid.
        if year == 2025:
            u = (west + width * .55 - left) / mw * cols
            v = (top - (south + height * .5)) / mh * rows
            half = min(cols, rows) * .18
            with aerial.crop((round(u-half), round(v-half), round(u+half), round(v+half))) as thumb:
                thumb.resize((240, 240), Image.Resampling.LANCZOS).save(
                    DIST / "assets/woodlawn.webp", quality=75, method=5)
    mosaic.close()
    sources = json.dumps(source_hashes, sort_keys=True, separators=(",", ":")).encode("ascii")
    return dict(bounds=[round(n, 10) for n in WGS84.transform_bounds(*bounds)],
                preview=preview_path.relative_to(DIST).as_posix(), image=image_path.relative_to(DIST).as_posix(),
                width=cols, height=rows, reprojectionErrorPixels=round(err, 4),
                sourceTileCount=len(source_hashes), sourceSha256=digest(sources),
                sha256=digest(image_path.read_bytes()), previewSha256=digest(preview_path.read_bytes()))


def write_json(path, data):
    path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf8")


def save_year(year, ids, meta):
    query = [("plot_id", "in", ids)]
    geometry = pq.read_table(TABLES / f"annual/plots_{year}.parquet",
                             columns=YEAR_COLUMNS, filters=query, use_threads=False).to_pylist()
    chips = pq.read_table(TABLES / f"images/committed_{year}.parquet",
                          columns=["plot_id", "close_available", "close_image_sha256"],
                          filters=query, use_threads=False).to_pylist()
    if {r["plot_id"] for r in geometry} != set(ids):
        raise ValueError(f"Pilot plots missing from annual geometry table in {year}")
    indexed = {r["plot_id"]: r for r in chips}
    if len(indexed) != len(chips):
        raise ValueError(f"Duplicate image records in {year}")
    cache = {}
    verified = 0
    try:
        for row in geometry:
            pid = row["plot_id"]
            if row["geometry_wkb"] is None:
                meta["missingRecords"].append([pid, year])
                meta["missingModelRecords"].append([pid, year])
                continue
            if digest(row["geometry_wkb"]) != row["geometry_sha256"]:
                raise ValueError(f"Footprint checksum differs for {pid} {year}")
            if row["image_geometry_basis"] != "dated_parcel":
                meta["referenceRecords"].append([pid, year, row["geometry_year"]])
            bounds = tuple(row[k] for k in ("xmin", "ymin", "xmax", "ymax"))
            keys = tile_indices(bounds, 1024)
            for xy in keys:
                if xy not in cache:
                    cache[xy] = tile(year, xy)
            shape = shapely.from_wkb(row["geometry_wkb"])
            original, mask = render_chip(shape, bounds, {k: cache[k] for k in keys}, CFG)
            # V12's close-input recipe masks the decoded JPEG, then encodes again.
            with Image.open(io.BytesIO(encode(original))) as decoded:
                with masked_input(decoded, mask) as model:
                    source = encode(model)
            expected = indexed.get(pid)
            if expected and expected["close_available"] and digest(source) == expected["close_image_sha256"]:
                dest = OUTPUT / "models" / pid
                dest.mkdir(exist_ok=True, parents=True)
                (dest / f"{year}.jpg").write_bytes(source)
                verified += 1
            else:
                meta["missingModelRecords"].append([pid, year])
            dest = OUTPUT / "plots" / pid
            dest.mkdir(exist_ok=True, parents=True)
            outline = ImageDraw.Draw(original)
            x0, y0, x1, y1 = bounds
            for poly in shapely.get_parts(shape):
                if poly.geom_type != "Polygon":
                    continue
                for ring in (poly.exterior, *poly.interiors):
                    contour = [((x-x0)*original.width/(x1-x0),(y1-y)*original.height/(y1-y0))
                               for x,y,*_ in ring.coords]
                    outline.line(contour, fill=(55,60,37), width=3)
                    outline.line(contour, fill=(239,241,147), width=2)
            original.save(dest / f"{year}.webp", quality=71, method=3)
            original.close()
            mask.close()
    finally:
        for image in cache.values():
            image.close()
    return verified


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--overview-only", action="store_true",
                        help="Build only the annual block group aerials and their manifest.")
    args = parser.parse_args()
    OUTPUT.mkdir(exist_ok=True, parents=True)
    annual = {}
    for year in range(2010, 2026):
        annual[year] = overview(year)
        print(f"{year} block group map: {annual[year]['sourceTileCount']} verified county tiles", flush=True)
    manifest = dict(group=GROUP, projection="EPSG:3857",
                    source="Cook County GIS annual orthophotography", years=annual)
    write_json(OUTPUT / "aerial-years.json", manifest)
    if args.overview_only:
        return
    ids = plot_ids()
    latest = annual[2025]
    meta = {"group": GROUP, "bounds": latest["bounds"], "width": latest["width"], "height": latest["height"],
            "projection": "EPSG:3857", "source": "Cook County GIS annual orthophotography",
            "overviewYear": 2025, "plotCount": len(ids), "reprojectionErrorPixels": latest["reprojectionErrorPixels"],
            "missingRecords": [], "missingModelRecords": [], "referenceRecords": []}
    matched = 0
    for year in range(2010, 2026):
        count = save_year(year, ids, meta)
        matched += count
        print(f"{year}: {count}/{len(ids)} exact model JPEGs", flush=True)
    meta["verifiedModelInputs"] = matched
    write_json(OUTPUT / "imagery.json", meta)
    print(f"{matched} verified model inputs; {len(meta['missingRecords'])} missing aerials", flush=True)


if __name__ == "__main__":
    main()
