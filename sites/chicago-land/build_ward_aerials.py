"""Render Ward 27's fixed annual frame from dated, georeferenced photography.

Requires rasterio, shapely, Pillow, pyproj, numpy and requests. The intermediate
COG windows and source receipts are kept outside the website.
"""
import argparse
import io
import json
import math
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
import requests
import shapely
from PIL import Image, ImageStat
from pyproj import Transformer
from shapely.geometry import box, shape

from build_pilot_media import DIST, ROOT, SITE, TILES, tile
from city_aerial_sources import asset_window, checksum, raster_modules, read, save

CACHE = ROOT / "tmp/atlas-ward27"
MEDIA = DIST / "ward27/media"
STAC = "https://planetarycomputer.microsoft.com/api/stac/v1"
MERCATOR = Transformer.from_crs(4326, 3857, always_xy=True)
GEOGRAPHIC = Transformer.from_crs(3857, 4326, always_xy=True)
NATIVE = Transformer.from_crs(4326, 3435, always_xy=True)
COUNTY_CACHE = CACHE / "source-thumbnails"
WIDTH = 2400


def shape_and_frame():
    ward = next(row for row in read(ROOT / "data/raw/plot_review_geography_v1/ward_rows.json")
                if str(row["ward"]) == "27")
    geom = shape(ward["the_geom"])
    w, s, e, n = MERCATOR.transform_bounds(*geom.bounds)
    pad = 0.035 * (e - w)
    b = (w-pad, s-pad, e+pad, n+pad)
    height = round(WIDTH * (b[3]-b[1])/(b[2]-b[0]))
    return geom, b, height


def feature_list(collection, year, bounds, params=None, cache_suffix=""):
    path = CACHE / "catalog" / f"{collection}-{year}{cache_suffix}.json"
    if path.exists():
        return read(path)
    query = {"collections": collection, "bbox": ",".join(str(v) for v in bounds),
             "limit": 100, "datetime": f"{year}-01-01/{year}-12-31", **(params or {})}
    response = requests.get(STAC + "/search", params=query, timeout=(12, 55))
    response.raise_for_status()
    result = response.json()["features"]
    save(path, result)
    return result


def naip_background(year, bounds, height):
    path = CACHE / "backdrops" / f"naip-{year}.png"
    receipt = path.with_suffix(".json")
    if receipt.exists() and path.exists():
        recorded=read(receipt)
        if year!=2017 or recorded.get("maskMethod")=="RGB footprint":
            return Image.open(path).convert("RGBA"),recorded
    items = feature_list("naip", year, GEOGRAPHIC.transform_bounds(*bounds))
    if not items:
        return None
    mosaic = np.zeros((height, WIDTH, 4), dtype=np.uint8)
    sources = []
    for feat in sorted(items, key=lambda v: v["id"]):
        data, alpha = asset_window(feat, "image", [1,2,3], bounds, WIDTH, height)
        if not np.any(alpha):
            continue
        rgb = data.transpose(1,2,0)
        mosaic[alpha, :3] = rgb[alpha]
        mosaic[alpha, 3] = 255
        sources.append({"item": feat["id"], "date": feat["properties"]["datetime"][:10],
                        "gsdMeters": feat["properties"].get("gsd")})
    fraction = float(np.mean(mosaic[:, :, 3] > 0))
    if fraction <= 0:
        raise ValueError(f"No USDA photographs overlap the {year} frame")
    image = Image.fromarray(mosaic)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    info = {"source": "USDA National Agriculture Imagery Program", "collection": "naip",
            "sourceUrl":STAC+"/collections/naip",
            "items": sources, "frameCoverage": round(fraction,6),"maskMethod":"RGB footprint"}
    save(receipt, info)
    return image, info


def satellite_background(year,bounds,height):
    path=CACHE/"backdrops"/f"sentinel-{year}.png"
    receipt=path.with_suffix(".json")
    w=round((bounds[2]-bounds[0])*math.cos(math.radians(41.9))/10)
    h=round(height*w/WIDTH)
    ri=raster_modules()
    from rasterio.features import geometry_mask
    ward=shapely.transform(shape_and_frame()[0],MERCATOR.transform,interleaved=False)
    in_ward=geometry_mask([ward],(h,w),ri.transform.from_bounds(*bounds,w,h),invert=True,all_touched=True)
    if path.exists() and receipt.exists():
        previous=read(receipt)
        image=Image.open(path).convert("RGBA")
        mosaic=np.array(image.resize((w,h),Image.Resampling.NEAREST))
        if np.all(mosaic[:,:,3][in_ward]>0) or previous.get("allWardScenesChecked"):
            return image,previous
        contributions=previous["items"]
    else:
        mosaic=np.zeros((h,w,4),dtype=np.uint8)
        contributions=[]
    # A cloud elsewhere in a large scene does not disqualify clear ward pixels.
    # Evaluate the per-pixel classification of the least cloudy scenes first.
    region=GEOGRAPHIC.transform_bounds(*bounds)
    growing_season=feature_list("sentinel-2-l2a",year,region,{
        "datetime":f"{year}-03-01/{year}-10-31","query":'{"eo:cloud_cover":{"lt":8}}'})
    whole_year=feature_list("sentinel-2-l2a",year,region,{
        "query":'{"eo:cloud_cover":{"lt":35}}'},"-annual")
    order=lambda item:(item["properties"]["eo:cloud_cover"],item["id"])
    items=sorted(growing_season,key=order)+sorted(whole_year,key=order)
    used={v["item"] for v in contributions}
    for item in items:
        if item["id"] in used:
            continue
        used.add(item["id"])
        scene, valid=asset_window(item,"SCL",[1],bounds,w,h)
        clear=valid & np.isin(scene[0],[2,4,5,6,7]) & (mosaic[:,:,3]==0)
        if not clear.any():
            continue
        rgb,covered=asset_window(item,"visual",[1,2,3],bounds,w,h)
        clear &= covered
        mosaic[clear,:3]=rgb.transpose(1,2,0)[clear]
        mosaic[clear,3]=255
        contributions.append({"item":item["id"],"date":item["properties"]["datetime"][:10]})
        if np.all(mosaic[:,:,3][in_ward]>0):
            break
    fraction=float(np.mean(mosaic[:,:,3]>0))
    if not fraction:
        raise ValueError(f"No valid Sentinel pixels for {year}")
    # Nearest-neighbor display preserves the satellite pixels' visible footprint.
    image=Image.fromarray(mosaic).resize((WIDTH,height),Image.Resampling.NEAREST)
    path.parent.mkdir(parents=True,exist_ok=True)
    image.save(path)
    info={"source":"Copernicus Sentinel-2 true-color satellite imagery","collection":"sentinel-2-l2a",
          "sourceUrl":STAC+"/collections/sentinel-2-l2a",
          "gsdMeters":10,"frameCoverage":round(fraction,6),"items":contributions,"allWardScenesChecked":True}
    save(receipt,info)
    return image,info


def county_export(year, bounds, height):
    url = f"https://gis.cookcountyil.gov/imagery/rest/services/CookOrtho{year}/ImageServer/exportImage"
    path = CACHE / "backdrops" / f"county-{year}.jpg"
    receipt = path.with_suffix(".json")
    if path.exists() and receipt.exists():
        return Image.open(path).convert("RGBA"), read(receipt)
    args = {"bbox": ",".join(f"{v:.4f}" for v in bounds), "size": f"{WIDTH},{height}",
            "bboxSR": 3857, "imageSR": 3857, "bandIds": "0,1,2", "f": "image", "format": "jpg",
            "interpolation": "RSP_BilinearInterpolation", "adjustAspectRatio": "false"}
    r = requests.get(url, params=args, timeout=(10,45))
    r.raise_for_status()
    with Image.open(io.BytesIO(r.content)) as source:
        if source.size != (WIDTH,height) or min(ImageStat.Stat(source).stddev) < 7:
            raise ValueError(f"Empty or missized county export for {year}")
        im = source.convert("RGBA")
    info = {"source": "Cook County GIS annual orthophotography", "layer": f"CookOrtho{year}",
            "sourceSha256": checksum(r.content), "frameCoverage": 1}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(r.content)
    save(receipt, info)
    return im, info


def illinois_background(year,program,bounds,height):
    name=f"IL_{program}_{year}"
    url=f"https://data.isgs.illinois.edu/arcgis/rest/services/Imagery/{name}/ImageServer/exportImage"
    stem=f"naip-{year}" if program=="NAIP" and year==2010 else f"isgs-{program.lower()}-{year}"
    path=CACHE/"backdrops"/f"{stem}.png"
    receipt=path.with_suffix(".json")
    if path.exists() and receipt.exists():
        return Image.open(path).convert("RGBA"),read(receipt)
    params={"bbox":",".join(f"{v:.4f}" for v in bounds),"bboxSR":3857,"imageSR":3857,
            "size":f"{WIDTH},{height}","bandIds":"0,1,2","format":"png32","f":"json",
            "interpolation":"RSP_BilinearInterpolation","adjustAspectRatio":"false"}
    metadata=requests.get(url,params=params,timeout=(10,55))
    metadata.raise_for_status()
    exported=metadata.json()
    extent=exported["extent"]
    actual=[extent[key] for key in ("xmin","ymin","xmax","ymax")]
    reference=extent["spatialReference"]
    if (reference.get("latestWkid",reference.get("wkid")) not in (3857,102100)
            or not np.allclose(actual,bounds,atol=.01,rtol=0)
            or urlsplit(exported["href"]).hostname!=urlsplit(url).hostname):
        raise ValueError(f"Unexpected Illinois export geography in {year}")
    response=requests.get(exported["href"],timeout=(10,55))
    response.raise_for_status()
    with Image.open(io.BytesIO(response.content)) as source:
        im=source.convert("RGBA")
    if im.size!=(WIDTH,height) or im.getchannel("A").getextrema()!=(255,255):
        raise ValueError(f"The Illinois {year} {program} orthophoto did not cover the frame")
    info={"source":("Cook County orthophotography via Illinois State Geological Survey" if program=="Cook"
                    else "USDA National Agriculture Imagery Program"),"collection":name,
          "gsdMeters":0.1524 if program=="Cook" else 1,"sourceSha256":checksum(response.content),
          "sourceUrl":url.rsplit("/",1)[0],"frameCoverage":1}
    if program=="NAIP" and year in (2010,2017):
        info["date"]={2010:"2010-06-25",2017:"2017-09-03"}[year]
    path.parent.mkdir(parents=True,exist_ok=True)
    im.save(path)
    save(receipt,info)
    return im,info


def archived_county(year, geom, bounds, height):
    """Downsample verified native tiles before joining; avoid a 60k-pixel intermediate."""
    ri = raster_modules()
    from rasterio.warp import reproject
    local = shapely.transform(geom, NATIVE.transform, interleaved=False)
    merc_to_native = Transformer.from_crs(3857, 3435, always_xy=True)
    w,s,e,n = merc_to_native.transform_bounds(*bounds)
    x0,y0,x1,y1 = (math.floor(v/1024) for v in (w,s,e,n))
    px = 128
    mosaic = np.zeros(((y1-y0+1)*px, (x1-x0+1)*px, 4), dtype=np.uint8)
    source_hashes = {}
    area = 0
    for x in range(x0, x1+1):
        for y in range(y0, y1+1):
            key = f"{x}_{y}"
            small = COUNTY_CACHE / str(year) / f"{key}.png"
            raw = TILES / str(year) / f"{key}.jpg"
            if raw.exists():
                with tile(year,(x,y),source_hashes) as source:
                    im = source.resize((px,px), Image.Resampling.LANCZOS)
            elif small.exists() and small.with_suffix(".json").exists():
                receipt=read(small.with_suffix(".json"))
                if receipt["derivativeSha256"]!=checksum(small.read_bytes()):
                    raise ValueError(f"Changed source thumbnail for {year}/{key}")
                source_hashes[key+".jpg"] = receipt["sha256"]
                with Image.open(small) as source:
                    im = source.convert("RGB").resize((px,px), Image.Resampling.LANCZOS)
            else:
                continue
            row, col = (y1-y)*px, (x-x0)*px
            mosaic[row:row+px,col:col+px,:3] = np.asarray(im)
            mosaic[row:row+px,col:col+px,3] = 255
            area += local.intersection(box(x*1024,y*1024,(x+1)*1024,(y+1)*1024)).area
    dest = np.zeros((4,height,WIDTH),dtype=np.uint8)
    reproject(mosaic.transpose(2,0,1),dest,src_crs="EPSG:3435",dst_crs="EPSG:3857",
              src_transform=ri.transform.from_origin(x0*1024,(y1+1)*1024,1024/px,1024/px),
              dst_transform=ri.transform.from_bounds(*bounds,WIDTH,height),
              src_alpha=4,dst_alpha=4,resampling=ri.enums.Resampling.bilinear)
    return Image.fromarray(dest.transpose(1,2,0)), {
        "source":"Cook County GIS annual orthophotography","layer":f"CookOrtho{year}",
        "sourceUrl":f"https://gis.cookcountyil.gov/imagery/rest/services/CookOrtho{year}/ImageServer",
        "wardCoverage":round(area/local.area,6),"sourceTileCount":len(source_hashes),
        "sourceSha256":checksum(json.dumps(source_hashes,sort_keys=True).encode())}


def render(year, args):
    geom, bounds, height = shape_and_frame()
    kind=args.background
    if kind=="auto":
        if year in (2013,2016,2018):
            kind="isgs-county"
        elif year==2017:
            kind="isgs-naip"
        elif year in (2020,2022,2024):
            kind="sentinel"
        else:
            kind="naip"
    if kind == "naip":
        result=(illinois_background(year,"NAIP",bounds,height) if year==2010
                else naip_background(year,bounds,height))
        if result is None:
            print(year, "no USDA acquisition", flush=True)
            return None
        image, background = result
    elif kind == "county":
        image, background = county_export(year,bounds,height)
    elif kind in ("isgs-county","isgs-naip"):
        image,background=illinois_background(year,"Cook" if kind=="isgs-county" else "NAIP",bounds,height)
        if kind=="isgs-county" and 2013<=year<=2016:
            # The state and original county mosaics differ by this fixed
            # Web Mercator translation at three widely separated ward controls.
            dx,dy=-0.64,1.17
            image=image.transform(image.size,Image.Transform.AFFINE,
                      (1,0,dx*WIDTH/(bounds[2]-bounds[0]),0,1,-dy*height/(bounds[3]-bounds[1])),
                      resample=Image.Resampling.BILINEAR)
            background={**background,"sourceSampleOffset3857Meters":[dx,dy]}
    elif kind == "archive":
        image=Image.new("RGBA",(WIDTH,height))
        background={}
    elif kind == "sentinel":
        image,background=satellite_background(year,bounds,height)
    else:
        raise ValueError("Unknown background")
    if background.get("layer") == f"CookOrtho{year}":
        coverage, backdrop_coverage, uncovered, label = 1, 0, 0, background["source"]
        sources = [background]
    else:
        aerial, original = archived_county(year,geom,bounds,height)
        sources=[original]
        context_file=CACHE/"context"/f"{year}.png"
        county=Image.new("RGBA",image.size)
        has_context=context_file.is_file() and context_file.with_suffix(".json").is_file()
        if has_context:
            context_info=read(context_file.with_suffix(".json"))
            with Image.open(context_file) as context:
                if context.size!=image.size or not np.allclose(context_info["bounds"],bounds,rtol=0,atol=0.05):
                    raise ValueError(f"Context crop frame mismatch in {year}")
                county.alpha_composite(context.convert("RGBA"))
            sources.append({"source":"Archived Cook County model context photographs",
                            "sourceSha256":context_info["sourceSha256"]})
        county.alpha_composite(aerial)
        ri=raster_modules()
        from rasterio.features import geometry_mask
        ward=shapely.transform(geom,MERCATOR.transform,interleaved=False)
        pixels=geometry_mask([ward],(height,WIDTH),
                    ri.transform.from_bounds(*bounds,WIDTH,height),invert=True)
        from_county=np.asarray(county.getchannel("A"))[pixels]>127
        from_backdrop=(np.asarray(image.getchannel("A"))[pixels]>127) & ~from_county
        coverage=float(np.mean(from_county))
        backdrop_coverage=float(np.mean(from_backdrop))
        uncovered=float(np.mean(~from_county & ~from_backdrop))
        if background:
            # Use one consistent context layer outside the ward. Keep original
            # county pixels there only where the backdrop itself lacks a photo.
            alpha=np.array(county.getchannel("A"))
            alpha[~pixels & (np.asarray(image.getchannel("A"))>127)]=0
            county.putalpha(Image.fromarray(alpha))
        image.alpha_composite(county)
        label=original["source"]
        if background:
            sources.append(background)
            label=f"Cook County aerial and {background['source']}"
    if not image.getchannel("A").getbbox():
        raise ValueError(f"No photographs available in {year}")
    archive_coverage=coverage
    if kind=="isgs-county":
        label="Cook County GIS annual orthophotography"
        credit="Cook County GIS · Illinois State Geological Survey"
        coverage+=backdrop_coverage
        coverage_note="County photography covers the entire ward."
    elif not background:
        credit="Cook County GIS"
        coverage_note=("County photography covers the entire ward." if coverage>=0.9999
                       else f"County photography covers {coverage:.1%} of Ward 27. "
                            "The map shows streets where an archived photo is unavailable.")
    elif background.get("collection")=="sentinel-2-l2a":
        credit="Cook County GIS · Copernicus Sentinel-2"
        dates=sorted(date.fromisoformat(s["date"]) for s in background["items"])
        observed=(dates[0].isoformat() if dates[0]==dates[-1] else
                  f"{dates[0]:%b}–{dates[-1]:%b %Y}")
        coverage_note=(f"County photos cover {coverage:.1%} of the ward. "
                       f"10 m Sentinel-2 satellite imagery covers {backdrop_coverage:.1%} ({observed}).")
        if uncovered>=0.0005:
            coverage_note+=f" No image for {uncovered:.1%}."
    elif coverage>=0.9999:
        credit="Cook County GIS" if background.get("layer") else "Cook County GIS · USDA NAIP"
        coverage_note="County photography covers the entire ward."
    else:
        credit="Cook County GIS · USDA NAIP"
        coverage_note=(f"County photography covers {coverage:.1%} of the ward. "
                       f"USDA aerial photography covers {backdrop_coverage:.1%}.")
        if uncovered>=0.0005:
            coverage_note+=f" No image for {uncovered:.1%}."
    MEDIA.mkdir(parents=True,exist_ok=True)
    record = {"bounds":[round(v,10) for v in GEOGRAPHIC.transform_bounds(*bounds)],
              "width":WIDTH,"height":height,"source":label,
              "countyWardCoverage":coverage,"archiveWardCoverage":archive_coverage,"sources":sources,
              "backgroundWardCoverage":0 if kind=="isgs-county" else backdrop_coverage,
              "mirrorWardCoverage":backdrop_coverage if kind=="isgs-county" else 0,
              "uncoveredWardFraction":uncovered,
              "credit":credit,
              "sourceUrl":(background["sourceUrl"] if kind=="isgs-county" else
                           f"https://gis.cookcountyil.gov/imagery/rest/services/CookOrtho{year}/ImageServer"),
              "coverageNote":coverage_note}
    for width, quality, suffix, key in ((WIDTH,73,"","image"),(720,65,"-preview","preview")):
        path = MEDIA / f"ward-{year}{suffix}.webp"
        mode="RGB" if image.getchannel("A").getextrema()==(255,255) else "RGBA"
        im = image.convert(mode).resize((width,round(height*width/WIDTH)),Image.Resampling.LANCZOS)
        im.save(path,quality=quality,method=5)
        record[key] = path.relative_to(DIST).as_posix()
        record["sha256" if key=="image" else "previewSha256"] = checksum(path.read_bytes())
    save(CACHE/"records"/f"{year}.json",record)
    print(year, label, f"{coverage:.1%} county aerial coverage", flush=True)
    return record


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--background",choices=["auto","county","isgs-county","isgs-naip","naip","archive","sentinel"],default="auto")
    parser.add_argument("--years",type=int,nargs="+",default=list(range(2010,2026)))
    parser.add_argument("--workers",type=int,default=2)
    args=parser.parse_args()
    raster_modules()
    with ThreadPoolExecutor(args.workers) as pool:
        list(pool.map(lambda year: render(year,args), args.years))
    years = {p.stem:read(p) for p in sorted((CACHE/"records").glob("*.json"))}
    if years:
        save(MEDIA/"aerial-years.json",{"area":"ward-27","projection":"EPSG:3857",
             "source":"Cook County and USDA aerial photographs, with selected same-year Sentinel-2 coverage",
             "years":years})


if __name__ == "__main__":
    main()
