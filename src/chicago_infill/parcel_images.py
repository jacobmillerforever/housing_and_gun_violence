"""Dated parcel image datasets. CMAP labels are weak labels, not image adjudication.

All spatial operations use EPSG:3435 (US survey feet). Source responses and
successful image receipts are immutable within one configured dataset version.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import time
import zipfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import shapely
from PIL import Image, ImageDraw
from pyproj import CRS, Transformer
from shapely.geometry import shape

from .arcgis_geometry import polygon_from_rings

IMAGERY = "https://gis.cookcountyil.gov/imagery/rest/services"
PARCELS = "https://gis.cookcountyil.gov/traditional/rest/services/parcelHistorical/MapServer"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def atomic_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + "." + uuid.uuid4().hex + ".partial")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf8")
    for attempt in range(6):
        try:
            tmp.replace(path)
            break
        except PermissionError as exc:
            # Windows readers/scanners can briefly deny atomic replacement.
            # Retry the same complete partial; never truncate the old checkpoint
            # or discard recoverable bytes if the denial persists.
            if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 5:
                raise
            time.sleep(min(0.1 * 2 ** attempt, 1.0))


def fetch(path, url, params=None):
    """Cache validated responses; changed parameters cannot reuse an old response."""
    path = Path(path)
    receipt = path.with_suffix(path.suffix + ".request.json")
    key = {"url": url, "params": params or {}}
    if path.exists() and receipt.exists():
        info = json.loads(receipt.read_text())
        if info["request"] != key:
            raise ValueError(f"Changed source request: {path}; use a new output version")
        data = path.read_bytes()
        if sha256(data) != info["sha256"]:
            raise ValueError(f"Cache checksum mismatch: {path}")
        return data
    path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(4):
        try:
            response = (requests.post(url, data=params, timeout=(20, 150))
                if params and "objectIds" in params else requests.get(url, params=params, timeout=(20, 150)))
            response.raise_for_status()
            data = response.content
            if "json" in response.headers.get("Content-Type", "") or data[:1] == b"{":
                obj = response.json()
                if isinstance(obj, dict) and obj.get("error"):
                    raise ValueError(str(obj["error"]))
            tmp = path.with_suffix(path.suffix + ".partial")
            tmp.write_bytes(data)
            tmp.replace(path)
            atomic_json(receipt, {"request": key, "resolved_url": response.url,
                "retrieved_utc": datetime.now(timezone.utc).isoformat(),
                "bytes": len(data), "sha256": sha256(data)})
            return data
        except (requests.RequestException, ValueError):
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)


def fetch_json(path, url, params=None):
    return json.loads(fetch(path, url, params))


def project(geometries, source, target=3435):
    transformer = Transformer.from_crs(source, target, always_xy=True)
    return shapely.transform(geometries, transformer.transform, interleaved=False)


def zoning_polygons(path):
    """Read an archived shapefile ZIP or unsimplified/simplified GeoJSON as supplied."""
    path = Path(path)
    if path.suffix == ".zip":
        import shapefile
        with zipfile.ZipFile(path) as z:
            shp = next(n for n in z.namelist() if n.lower().endswith(".shp") and not n.startswith("__MACOSX"))
            stem = shp[:-4]
            names = {n.lower(): n for n in z.namelist()}
            args = {ext: io.BytesIO(z.read(names[(stem + "." + ext).lower()])) for ext in ["shp", "shx", "dbf"]}
            reader = shapefile.Reader(**args, encoding="latin1")
            crs = CRS.from_wkt(z.read(names[(stem + ".prj").lower()]).decode())
            records = []
            for r in reader.iterShapeRecords():
                starts = list(r.shape.parts) + [len(r.shape.points)]
                rings = [r.shape.points[a:b] for a,b in zip(starts,starts[1:])]
                records.append((r.record.as_dict(), polygon_from_rings({"rings":rings})[0]))
    else:
        obj = json.loads(path.read_text(encoding="utf8"))
        # RFC7946 default is WGS84; older files may declare a CRS explicitly.
        crs = obj.get("crs", {}).get("properties", {}).get("name", "EPSG:4326")
        records = [(r["properties"], shape(r["geometry"]) if r.get("geometry") else shapely.GeometryCollection()) for r in obj["features"]]
    rows = []
    for attrs, geometry in records:
        attrs = {k.lower(): v for k, v in attrs.items()}
        code = attrs.get("zone_class", attrs.get("zoneclass", attrs.get("zoning", attrs.get("name"))))
        if code is None:
            raise ValueError(f"Unknown zoning schema: {list(attrs)}")
        rows.append((str(code).upper().strip(), geometry))
    geometries = project(np.array([r[1] for r in rows], dtype=object), crs)
    repaired = ~shapely.is_valid(geometries)
    geometries = shapely.make_valid(geometries)
    return pd.DataFrame({"zone_class": [r[0] for r in rows], "geometry_wkb": shapely.to_wkb(geometries),
        "geometry_repaired": repaired, "geometry_empty": shapely.is_empty(geometries)})


def chip_bounds(geometry, config):
    xmin, ymin, xmax, ymax = geometry.bounds
    side = max(config["minimum_chip_feet"], xmax - xmin + 2 * config["chip_padding_feet"],
               ymax - ymin + 2 * config["chip_padding_feet"])
    # Half-foot aligned pixels make neighboring tile mosaics join without resampling.
    side = math.ceil(side / config["tile_pixel_feet"]) * config["tile_pixel_feet"]
    cx, cy = (xmin + xmax) / 2, (ymin + ymax) / 2
    px = config["tile_pixel_feet"]
    left, bottom = math.floor((cx - side / 2) / px) * px, math.floor((cy - side / 2) / px) * px
    return left, bottom, left + side, bottom + side


def zoning_source_year(year, config):
    available = sorted(map(int, config["zoning"]))
    if str(year) in config["zoning"]:
        return year
    if config.get("zoning_imputation") == "nearest_year_tie_earlier":
        return min(available, key=lambda y: (abs(y-year), y))
    raise ValueError(f"No zoning for {year}; imputation not authorized")


def spatial_split(bounds, config):
    """Only whole chips inside buffered grid interiors enter supervised splits."""
    x0, y0, x1, y1 = bounds
    size = config["split_block_feet"]
    gx, gy = math.floor((x0+x1)/2/size), math.floor((y0+y1)/2/size)
    block = f"{gx}_{gy}"
    digest = hashlib.sha256(f'{config["split_seed"]}:{block}'.encode()).digest()
    u = int.from_bytes(digest[:8], "big") / 2**64
    split = "train" if u < config["train_fraction"] else "val" if u < config["train_fraction"] + config["validation_fraction"] else "test"
    b = config["split_buffer_feet"]
    interior = x0 >= gx*size+b and y0 >= gy*size+b and x1 <= (gx+1)*size-b and y1 <= (gy+1)*size-b
    return block, split, bool(interior)


def overlap_labels(parcels, cmap_geometries, cmap_codes, config):
    """Require >=90% parcel area in one class; never equate all non-4110 with housing."""
    tree = shapely.STRtree(cmap_geometries)
    shapely.prepare(cmap_geometries)
    rows = []
    for g in parcels:
        indices = tree.query(g, predicate="intersects")
        if len(indices) == 1 and shapely.covers(cmap_geometries[indices[0]], g):
            code = str(cmap_codes[indices[0]])
            label = 1 if code in config["cmap_vacant_codes"] else 0 if code in config["cmap_nonvacant_codes"] else None
            rows.append({"vacant_label":label,"cmap_vacant_share":float(label==1),
                "cmap_nonvacant_share":float(label==0),"cmap_codes":json.dumps({code:g.area}),
                "label_source":"CMAP_area_weak_label" if label is not None else "needs_image_review"})
            continue
        areas = {}
        for i in indices:
            area = g.intersection(cmap_geometries[i]).area
            if area > 0:
                code = str(cmap_codes[i])
                areas[code] = areas.get(code, 0.) + area
        by_class = {"vacant": [], "nonvacant": []}
        for i in indices:
            code = str(cmap_codes[i])
            category = "vacant" if code in config["cmap_vacant_codes"] else "nonvacant" if code in config["cmap_nonvacant_codes"] else None
            if category:
                by_class[category].append(cmap_geometries[i])
        shares = {k: g.intersection(shapely.union_all(v)).area/g.area if v else 0. for k,v in by_class.items()}
        if shares["vacant"] >= config["label_area_share"] and shares["nonvacant"] < .05:
            label = 1
        elif shares["nonvacant"] >= config["label_area_share"] and shares["vacant"] < .05:
            label = 0
        else:
            label = None
        rows.append({"vacant_label": label, "cmap_vacant_share": shares["vacant"],
            "cmap_nonvacant_share": shares["nonvacant"], "cmap_codes": json.dumps(areas, sort_keys=True),
            "label_source": "CMAP_area_weak_label" if label is not None else "needs_image_review"})
    return pd.DataFrame(rows)


def tile_indices(bounds, tile_feet):
    x0, y0, x1, y1 = bounds
    return [(x,y) for x in range(math.floor(x0/tile_feet), math.ceil(x1/tile_feet))
            for y in range(math.floor(y0/tile_feet), math.ceil(y1/tile_feet))]


MAX_MOSAIC_PIXELS = 16 * 1024**2


def _strip_resize(bounds, tiles, config, tile_loader=None):
    """Pillow's separable Lanczos resize without allocating the full mosaic.

Horizontal filtering is independent for each source row. Assemble bounded
native-resolution strips, filter them horizontally, then apply the vertical
filter once to the narrow intermediate. This preserves global alignment and
the pixel values of the original full-mosaic resize, including tile seams.
"""
    x0,y0,x1,y1=bounds
    res,size=config["tile_pixel_feet"],config["tile_feet"]
    width,height=round((x1-x0)/res),round((y1-y0)/res)
    pixels=config["chip_pixels"]
    tile_pixels=round(size/res)
    placements=[(key,round((key[0]*size-x0)/res),round((y1-(key[1]+1)*size)/res))
                for key in tile_indices(bounds,size)]
    strip_height=max(1,min(height,MAX_MOSAIC_PIXELS//width))
    intermediate=Image.new("RGB",(pixels,height))
    try:
        for top in range(0,height,strip_height):
            h=min(strip_height,height-top)
            strip=Image.new("RGB",(width,h))
            try:
                for key,left,tile_top in placements:
                    if tile_top>=top+h or tile_top+tile_pixels<=top:
                        continue
                    tile=tile_loader(key) if tile_loader else tiles[key]
                    try:
                        strip.paste(tile,(left,tile_top-top))
                    finally:
                        if tile_loader:
                            tile.close()
                with strip.resize((pixels,h),Image.Resampling.LANCZOS) as reduced:
                    intermediate.paste(reduced,(0,top))
            finally:
                strip.close()
        return intermediate.resize((pixels,pixels),Image.Resampling.LANCZOS)
    finally:
        intermediate.close()


def render_chip(geometry, bounds, tiles, config, *, tile_loader=None):
    """Full parcel crop plus a separate binary parcel mask; no color-coded labels."""
    x0,y0,x1,y1 = bounds
    res, size = config["tile_pixel_feet"], config["tile_feet"]
    width, height = round((x1-x0)/res), round((y1-y0)/res)
    pixels = config["chip_pixels"]
    if width*height>MAX_MOSAIC_PIXELS:
        rgb=_strip_resize(bounds,tiles,config,tile_loader)
    else:
        mosaic = Image.new("RGB", (width, height))
        try:
            for (tx,ty), tile in tiles.items():
                mosaic.paste(tile, (round((tx*size-x0)/res), round((y1-(ty+1)*size)/res)))
            rgb = mosaic.resize((pixels,pixels), Image.Resampling.LANCZOS)
        finally:
            mosaic.close()
    mask = Image.new("L", (pixels,pixels), 0)
    draw = ImageDraw.Draw(mask)
    def coords(ring):
        return [((x-x0)/(x1-x0)*pixels, (y1-y)/(y1-y0)*pixels) for x,y,*_ in ring.coords]
    for poly in shapely.get_parts(geometry):
        if poly.geom_type != "Polygon":
            continue
        draw.polygon(coords(poly.exterior), fill=255)
        for hole in poly.interiors:
            draw.polygon(coords(hole), fill=0)
    return rgb, mask


def masked_input(rgb, mask):
    """Retain parcel pixels; neutral gray prevents neighboring houses defining class."""
    return Image.composite(rgb, Image.new("RGB", rgb.size, (127,127,127)), mask)
