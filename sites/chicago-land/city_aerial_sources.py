"""Shared georeferencing and range-based COG reads for the city and ward photographs."""
import hashlib
import json
import math
import os
from functools import lru_cache
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import certifi
import numpy as np
import requests
from pyproj import Transformer
from shapely.geometry import box, shape

SITE=Path(__file__).resolve().parent
ROOT=SITE.parents[1] if len(SITE.parents)>1 else SITE
DIST=SITE/"dist"
TILES=ROOT/"data/raw/residential-plots-v1/tiles"
STAC="https://planetarycomputer.microsoft.com/api/stac/v1"
COG_TOKEN="https://planetarycomputer.microsoft.com/api/sas/v1/token"
MERCATOR=Transformer.from_crs(4326,3857,always_xy=True)
GEOGRAPHIC=Transformer.from_crs(3857,4326,always_xy=True)
WORK=Path(os.environ.get("CITY_AERIAL_WORK",ROOT/"tmp/chicago-citywide-aerial"))
NATIVE_CACHE=WORK/"native"
MOSAIC_YEARS=(2020,2022,2024)
BOUNDARY=Path(os.environ.get("CITY_AERIAL_BOUNDARY",ROOT/"data/raw/chicago_boundary/2026-09-21T1742082155150000-1f7917/sample.json"))


def city_shape():
    return shape(read(BOUNDARY)[0]["the_geom"])


def read(path):
    return json.loads(path.read_bytes())


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent,mode="w",encoding="utf8",delete=False) as staged:
        json.dump(obj,staged,separators=(",",":"))
    Path(staged.name).replace(path)


def checksum(content):
    return hashlib.sha256(content).hexdigest()


def raster_modules():
    # Temporary installation is convenient on the research workstation.
    extras = ROOT / "tmp/atlas-ward27/geolibs"
    if extras.is_dir() and str(extras) not in sys.path:
        sys.path.insert(0, str(extras))
    import rasterio
    import rasterio.vrt
    return rasterio


@lru_cache(maxsize=8)
def container_token(account, container):
    response = requests.get(f"{COG_TOKEN}/{account}/{container}", timeout=(10,40))
    response.raise_for_status()
    return response.json()["token"]


def asset_window(item, asset, indexes, bounds, w, h):
    """Read only the COG blocks needed by this Web Mercator frame and size."""
    rasterio = raster_modules()
    href = item["assets"][asset]["href"]
    parts = urlsplit(href)
    token = container_token(parts.hostname.split(".")[0],parts.path.strip("/").split("/")[0])
    url = href + "?" + token
    opts = {"GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR", "CURL_CA_BUNDLE": certifi.where(),
            "GDAL_HTTP_TIMEOUT": "60", "GDAL_HTTP_CONNECTTIMEOUT": "10",
            "GDAL_HTTP_MAX_RETRY": "2", "VSI_CACHE": "FALSE", "CPL_VSIL_CURL_USE_HEAD": "NO"}
    ground_gsd = (bounds[2]-bounds[0])*math.cos(math.radians(41.9))/w
    native_gsd = item["properties"].get("gsd") or ground_gsd
    overview_level = max(-1, math.floor(math.log2(ground_gsd/native_gsd)) - 1)
    open_options = {"OVERVIEW_LEVEL":overview_level} if overview_level >= 0 else {}
    resampling=rasterio.enums.Resampling.nearest if asset=="SCL" else rasterio.enums.Resampling.bilinear
    dest_transform=rasterio.transform.from_bounds(*bounds,w,h)
    with rasterio.Env(**opts), rasterio.open(url, **open_options) as src:
        bands=item["assets"][asset].get("eo:bands",[])
        if (rasterio.enums.ColorInterp.alpha in src.colorinterp and len(bands)==4
                and bands[3].get("common_name")=="nir"):
            # Some USDA RGBIR COGs advertise their infrared intensity as TIFF alpha.
            # Warp the three real color channels and their valid footprint explicitly.
            from rasterio.warp import reproject, transform_bounds
            clip=transform_bounds("EPSG:3857",src.crs,*bounds)
            rect=box(*clip).intersection(box(*src.bounds))
            out=np.zeros((4,h,w),dtype=np.uint8)
            if not rect.is_empty and rect.area:
                window=rasterio.windows.from_bounds(*rect.bounds,transform=src.transform)
                native=src.read(indexes,window=window)
                rgb=np.concatenate((native,np.any(native!=0,axis=0,keepdims=True).astype("uint8")*255))
                reproject(rgb,out,src_crs=src.crs,dst_crs="EPSG:3857",
                          src_transform=rasterio.transform.from_bounds(*rect.bounds,native.shape[2],native.shape[1]),
                          dst_transform=dest_transform,src_alpha=4,dst_alpha=4,resampling=resampling)
            return out[:3],out[3]>0
        with rasterio.vrt.WarpedVRT(src,crs="EPSG:3857",width=w,height=h,transform=dest_transform,
                add_alpha=rasterio.enums.ColorInterp.alpha not in src.colorinterp,resampling=resampling) as vrt:
            data=vrt.read(indexes)
            alpha=vrt.read(vrt.count)>0
    return data, alpha
