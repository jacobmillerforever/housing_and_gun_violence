"""Build dated Chicago photographs as XYZ WebPs with one HTTP-range archive per year."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import lru_cache
import hashlib
import io
import json
import math
import os
from pathlib import Path
import shutil
import sys
import threading
import time
from urllib.parse import quote

import numpy as np
from PIL import Image
from pyproj import Transformer
import requests
import shapely
from shapely.geometry import box

from city_aerial_sources import (DIST, GEOGRAPHIC, MERCATOR, MOSAIC_YEARS, NATIVE_CACHE, ROOT, STAC,
                                TILES, WORK, asset_window, checksum, city_shape, raster_modules, read, save)

OUTPUT=Path(os.environ.get("CITY_AERIAL_OUTPUT",DIST/"citywide/aerial"))
HALF=math.pi*6378137
SIZE=512
MIN_Z,MAX_Z=10,16
COUNTY_YEARS={2010,2011,2012,2013,2014,2015,2016,2018}
STATE_NAIP={2017,2019}
STAC_NAIP={2021,2023,2025}
STATE="https://data.isgs.illinois.edu/arcgis/rest/services/Imagery"
COUNTY="https://gis.cookcountyil.gov/imagery/rest/services"
REGION=shapely.transform(city_shape(),MERCATOR.transform,interleaved=False)
shapely.prepare(REGION)
NATIVE=Transformer.from_crs(3857,3435,always_xy=True)
HTTP=threading.local()


def bounds(z,x,y):
    span=2*HALF/(2**z)
    return (-HALF+x*span,HALF-(y+1)*span,-HALF+(x+1)*span,HALF-y*span)


@lru_cache(maxsize=16)
def grid(z):
    w,s,e,n=REGION.bounds
    span=2*HALF/(2**z)
    return {(x,y) for x in range(math.floor((w+HALF)/span),math.ceil((e+HALF)/span))
            for y in range(math.floor((HALF-n)/span),math.ceil((HALF-s)/span))
            if REGION.intersects(box(*bounds(z,x,y)))}


def mask(b,w,h):
    ri=raster_modules()
    from rasterio.features import geometry_mask
    return geometry_mask([REGION],(h,w),ri.transform.from_bounds(*b,w,h),invert=True)


def response(url,params=None):
    if not hasattr(HTTP,"session"):HTTP.session=requests.Session()
    for attempt in range(4):
        try:
            r=HTTP.session.get(url,params=params,timeout=(12,75))
            r.raise_for_status()
            return r
        except (requests.ConnectionError,requests.Timeout,requests.HTTPError):
            if attempt==3: raise
            time.sleep(2**attempt)


@lru_cache(maxsize=12)
def catalog(collection,year):
    path=WORK/"catalog"/f"{collection}-{year}.json"
    if path.exists():return read(path)
    query={"collections":collection,"bbox":",".join(map(str,city_shape().bounds)),
           "datetime":f"{year}-01-01/{year}-12-31","limit":100}
    if collection=="sentinel-2-l2a":
        query.update(datetime=f"{year}-03-01/{year}-10-30",sortby="+properties.eo:cloud_cover",
                     query='{"eo:cloud_cover":{"lt":15}}')
    items=response(STAC+"/search",query).json()["features"]
    if not items:raise RuntimeError(f"No {collection} items for {year}")
    if collection=="naip" and len(items)==query["limit"]:
        raise RuntimeError("NAIP search requires pagination")
    save(path,items)
    return items


def state_url(year):
    prog="Cook" if year in COUNTY_YEARS else "NAIP"
    return f"{STATE}/IL_{prog}_{year}/ImageServer"


def state_image(year,b,w,h):
    params={"bbox":",".join(f"{v:.5f}" for v in b),"bboxSR":3857,"imageSR":3857,
            "size":f"{w},{h}","bandIds":"0,1,2","format":"jpgpng","f":"image",
            "interpolation":"RSP_BilinearInterpolation","adjustAspectRatio":"false"}
    r=response(state_url(year)+"/exportImage",params)
    with Image.open(io.BytesIO(r.content)) as src:
        if src.size!=(w,h):raise ValueError(f"Unexpected {year} state image dimensions {src.size}")
        image=src.convert("RGBA")
    return image,None


@lru_cache(maxsize=8)
def naip_items(year):
    return [(i,box(*MERCATOR.transform_bounds(*i["bbox"][:4]))) for i in sorted(catalog("naip",year),key=lambda k:k["id"])]


def naip_image(year,b,w,h):
    frame=box(*b)
    out=np.zeros((h,w,4),dtype=np.uint8)
    for item,footprint in naip_items(year):
        if not frame.intersects(footprint):continue
        rgb,alpha=asset_window(item,"image",[1,2,3],b,w,h)
        out[alpha,:3]=rgb.transpose(1,2,0)[alpha]
        out[alpha,3]=255
    return Image.fromarray(out),None


@lru_cache(maxsize=2)
def satellite_year(year):
    crate=WORK/"satellite"/str(year)
    path,receipt=crate/"rgb.webp",crate/"coverage.json"
    if path.exists() and receipt.exists():
        info=read(receipt)
        if checksum(path.read_bytes())!=info["sha256"]:raise ValueError("Satellite source digest changed")
        with Image.open(path) as src: photo=src.convert("RGBA")
        return photo,info
    # About 10 ground metres per pixel; keep visually faithful pixels on zoom.
    b=REGION.bounds
    w=math.ceil((b[2]-b[0])*.745/10)
    h=math.ceil((b[3]-b[1])*.745/10)
    city=mask(b,w,h)
    out=np.zeros((h,w,4),dtype=np.uint8)
    scenes=[]
    for item in sorted(catalog("sentinel-2-l2a",year),key=lambda i:(i["properties"]["eo:cloud_cover"],i["id"])):
        scl,valid=asset_window(item,"SCL",[1],b,w,h)
        use=valid & np.isin(scl[0],[2,4,5,6,7]) & (out[:,:,3]==0) & city
        if not use.any():continue
        rgb,visible=asset_window(item,"visual",[1,2,3],b,w,h)
        use &= visible
        if not use.any():continue
        out[use,:3]=rgb.transpose(1,2,0)[use]
        out[use,3]=255
        scenes.append({"id":item["id"],"date":item["properties"]["datetime"][:10],"pixels":int(use.sum())})
        if np.all(out[:,:,3][city]):break
    if not scenes:raise ValueError(f"No usable satellite pixels in {year}")
    image=Image.fromarray(out)
    crate.mkdir(parents=True,exist_ok=True)
    image.save(path,quality=90,method=3)
    info={"bounds":list(b),"items":scenes,"sha256":checksum(path.read_bytes()),"groundResolutionMeters":10}
    save(receipt,info)
    return image,info


@lru_cache(maxsize=120)
def native(year,x,y):
    name=f"{x}_{y}.jpg"
    reduced=NATIVE_CACHE/str(year)/name
    original=TILES/str(year)/name
    if reduced.is_file():
        raw=reduced.read_bytes()
        expected=read(reduced.with_suffix(".json"))["derivativeSha256"]
    elif original.is_file():
        raw=original.read_bytes()
        record=read(original.with_suffix(".jpg.request.json"))
        params=record["request"]["params"]
        if (str(params["bboxSR"])!="3435" or str(params["imageSR"])!="3435" or
                [float(v) for v in params["bbox"].split(",")]!=[x*1024,y*1024,(x+1)*1024,(y+1)*1024] or
                not record["request"]["url"].endswith(f"{year}/ImageServer/exportImage")):
            raise ValueError(f"Unmatched tile geography {year}/{name}")
        expected=record["sha256"]
    else:return None
    if checksum(raw)!=expected:raise ValueError(f"Changed source {year}/{name}")
    with Image.open(io.BytesIO(raw)) as source:
        source.draft("RGB",(512,512))
        rgb=np.array(source.convert("RGB").resize((384,384),Image.Resampling.LANCZOS))
        if rgb.max()<3 or rgb.min()>252:return None
        return rgb


def archive_image(year,b,w,h):
    if not (NATIVE_CACHE/str(year)/"complete.json").exists():
        raise FileNotFoundError(f"Restore original tiles for {year} before rendering")
    ri=raster_modules()
    from rasterio.warp import reproject
    x0,y0,x1,y1=[math.floor(v/1024) for v in NATIVE.transform_bounds(*b)]
    span=384
    src=np.zeros(((y1-y0+1)*span,(x1-x0+1)*span,4),dtype=np.uint8)
    for x in range(x0,x1+1):
        for y in range(y0,y1+1):
            rgba=native(year,x,y)
            if rgba is None:continue
            row,col=(y1-y)*span,(x-x0)*span
            src[row:row+span,col:col+span,:3]=rgba
            src[row:row+span,col:col+span,3]=255
    out=np.zeros((4,h,w),dtype=np.uint8)
    reproject(src.transpose(2,0,1),out,src_crs="EPSG:3435",dst_crs="EPSG:3857",
              src_transform=ri.transform.from_origin(x0*1024,(y1+1)*1024,1024/span,1024/span),
              dst_transform=ri.transform.from_bounds(*b,w,h),src_alpha=4,dst_alpha=4,
              resampling=ri.enums.Resampling.bilinear)
    photo,info=satellite_year(year)
    sw,ss,se,sn=info["bounds"]
    dx,dy=photo.width/(se-sw),photo.height/(sn-ss)
    satellite=photo.transform((w,h),Image.Transform.EXTENT,((b[0]-sw)*dx,(sn-b[3])*dy,
                        (b[2]-sw)*dx,(sn-b[1])*dy),resample=Image.Resampling.NEAREST)
    county=Image.fromarray(out.transpose(1,2,0))
    satellite.alpha_composite(county)
    return satellite,out[3]>127


def photo(year,b,w,h):
    if year in COUNTY_YEARS or year in STATE_NAIP:return state_image(year,b,w,h)
    if year in STAC_NAIP:return naip_image(year,b,w,h)
    return archive_image(year,b,w,h)


def area_tile(year,z,x,y):return WORK/"windows"/str(year)/str(z)/str(x)/f"{y}.webp"


def encode(path,image,quality=74):
    path.parent.mkdir(parents=True,exist_ok=True)
    if image.getchannel("A").getextrema()==(255,255):image=image.convert("RGB")
    target=path.with_suffix(".part")
    image.save(target,format="WEBP",quality=quality,method=2)
    target.replace(path)


def render_chunk(year,mx,my,step):
    marker=WORK/"windows"/str(year)/"receipts"/f"{mx}-{my}.json"
    if marker.exists():return read(marker)
    valid=grid(MAX_Z)
    keys=[(x,y) for x in range(mx,mx+step) for y in range(my,my+step) if (x,y) in valid]
    if not keys:return {}
    box1,box2=bounds(MAX_Z,mx,my),bounds(MAX_Z,mx+step-1,my+step-1)
    b=(box1[0],box2[1],box2[2],box1[3])
    w=step*SIZE
    image,county=photo(year,b,w,w)
    if image.size!=(w,w):raise ValueError("Invalid image dimensions")
    inside=mask(b,w,w)
    present=(np.array(image.getchannel("A"))>127)&inside
    if county is not None: primary_count=int((county&inside).sum())
    else:primary_count=int(present.sum())
    stats={"landPixels":int(inside.sum()),"imagePixels":int(present.sum()),"primaryPixels":primary_count,
           "sourceSha256":checksum(image.tobytes())}
    # Do not include pixels beyond Chicago in a municipal basemap, even at shoreline edges.
    image.putalpha(Image.fromarray(present.astype(np.uint8)*255))
    for x,y in keys:
        col,row=(x-mx)*SIZE,(y-my)*SIZE
        encode(area_tile(year,MAX_Z,x,y),image.crop((col,row,col+SIZE,row+SIZE)))
        if county is not None:
            # Classify 16x16-pixel cells as county, satellite, or mixed.
            # Parcel captions can identify uncertainty at a source boundary.
            rows=slice(row,row+SIZE); cols=slice(col,col+SIZE)
            county_bits=(county[rows,cols]&present[rows,cols]).reshape(32,16,32,16).any(axis=(1,3))
            sat_bits=(~county[rows,cols]&present[rows,cols]).reshape(32,16,32,16).any(axis=(1,3))
            if not sat_bits.any(): desc=1
            elif not county_bits.any(): desc=2
            else:
                desc=base64.b64encode(np.packbits(np.stack([county_bits,sat_bits])).tobytes()).decode()
            stats.setdefault("sourceGrid",{})[f"{x}/{y}"]=desc
    save(marker,stats)
    return stats


def parent_tile(year,z,x,y):
    merged=Image.new("RGBA",(SIZE*2,SIZE*2))
    for dx in range(2):
        for dy in range(2):
            source=area_tile(year,z+1,2*x+dx,2*y+dy)
            if source.exists():
                with Image.open(source) as photo: merged.paste(photo.convert("RGBA"),(dx*SIZE,dy*SIZE))
    encode(area_tile(year,z,x,y),merged.resize((SIZE,SIZE),Image.Resampling.LANCZOS))


def summary_images(year,destination):
    z=11
    gw=grid(z)
    west,east=min(x for x,y in gw),max(x for x,y in gw)
    north,south=min(y for x,y in gw),max(y for x,y in gw)
    overview=Image.new("RGBA",((east-west+1)*SIZE,(south-north+1)*SIZE))
    for x,y in gw:
        with Image.open(area_tile(year,z,x,y)) as src:overview.paste(src.convert("RGBA"),((x-west)*SIZE,(y-north)*SIZE))
    nw,se=bounds(z,west,north),bounds(z,east,south)
    root_bounds=(nw[0],se[1],se[2],nw[3])
    b=REGION.bounds
    dx,dy=overview.width/(root_bounds[2]-root_bounds[0]),overview.height/(root_bounds[3]-root_bounds[1])
    region=((b[0]-root_bounds[0])*dx,(root_bounds[3]-b[3])*dy,(b[2]-root_bounds[0])*dx,(root_bounds[3]-b[1])*dy)
    for width,name,quality in [(580,"preview.webp",64),(1350,"overview.webp",74)]:
        h=round(width*(b[3]-b[1])/(b[2]-b[0]))
        img=overview.transform((width,h),Image.Transform.EXTENT,region,resample=Image.Resampling.BICUBIC)
        encode(destination/name,img,quality)


def stage(destination,year,purge):
    """Upload private completed display derivatives. Never upload research inputs."""
    if os.environ.get("CITY_AERIAL_CLOUD_WORKER")=="1":
        from google.auth import default
        from google.auth.transport.requests import AuthorizedSession
        credentials,_=default(scopes=["https://www.googleapis.com/auth/devstorage.read_write"])
        session=AuthorizedSession(credentials)
    else:
        from provision_citywide import session as atlas_session
        session=atlas_session()
    folder=f"releases/citywide-2010-2025-v1/citywide/aerial/{year}"
    for name in ("tiles.bin","index.json","preview.webp","overview.webp","coverage.json"):
        path=destination/name
        cloud_upload(session,path,f"{folder}/{name}")
    if purge: (destination/"tiles.bin").unlink()


def cloud_upload(session,path,name):
    import base64
    bucket="chicagolotbylot-atlas-prod"
    api=f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{quote(name,safe='')}"
    with path.open("rb") as src:
        md5=base64.b64encode(hashlib.file_digest(src,"md5").digest()).decode()
    for attempt in range(4):
        check=session.get(api,params={"fields":"size,md5Hash"},timeout=(10,30))
        if check.status_code==200:
            if check.json().get("md5Hash")!=md5:raise ValueError("Different staged object: "+name)
            return
        if check.status_code!=404:check.raise_for_status()
        try:
            with path.open("rb") as src:
                posted=session.post(f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o",
                      params={"uploadType":"media","name":name,"ifGenerationMatch":0},
                      headers={"Content-Type":{".webp":"image/webp",".json":"application/json"}.get(path.suffix,"application/octet-stream")},
                      data=src,timeout=(15,300))
            if posted.status_code in (200,201):
                if posted.json().get("md5Hash")!=md5:raise ValueError("Upload checksum mismatch: "+name)
                return
            if posted.status_code not in (408,412,429,500,502,503,504):posted.raise_for_status()
        except (requests.Timeout,requests.ConnectionError):
            if attempt==3:raise
        time.sleep(2**attempt)
    raise RuntimeError("Upload did not verify: "+name)


def assemble(year,workers,step,upload):
    destination=OUTPUT/str(year)
    destination.mkdir(parents=True,exist_ok=True)
    if (destination/"coverage.json").is_file():
        if upload and (destination/"tiles.bin").exists():stage(destination,year,True)
        return read(destination/"coverage.json")
    scratch=WORK/"windows"/str(year)
    tag=scratch/"year.json"
    if tag.exists() and read(tag)!={"year":year,"step":step,"maxZoom":MAX_Z}:
        raise RuntimeError(f"Previous scratch run is incomplete: {read(tag)}")
    save(tag,{"year":year,"step":step,"maxZoom":MAX_Z})
    chunks=sorted({(x//step*step,y//step*step) for x,y in grid(MAX_Z)})
    if year in STAC_NAIP:naip_items(year)
    if year in MOSAIC_YEARS:satellite_year(year)
    receipts=[]
    print(f"{year}: {len(chunks)} windows; {len(grid(MAX_Z))} highest-resolution tiles",flush=True)
    with ThreadPoolExecutor(workers) as pool:
        pending=chunks
        for attempt in range(3):
            futures={pool.submit(render_chunk,year,x,y,step):(x,y) for x,y in pending}
            pending=[]
            for f in as_completed(futures):
                try:receipts.append(f.result())
                except (OSError,RuntimeError,ValueError,requests.RequestException):
                    if attempt==2:raise
                    pending.append(futures[f])
                    continue
                if len(receipts)%30==0:print(f"{year} windows {len(receipts)}/{len(chunks)}",flush=True)
            if not pending:break
            print(f"{year}: retrying {len(pending)} unavailable windows",flush=True)
        for z in range(MAX_Z-1,MIN_Z-1,-1):
            list(pool.map(lambda pair:parent_tile(year,z,*pair),sorted(grid(z))))
    summary_images(year,destination)
    index={}
    digest=hashlib.sha256()
    archive=destination/"tiles.bin"
    building=archive.with_suffix(".part")
    with building.open("wb") as out:
        for z in range(MIN_Z,MAX_Z+1):
            rows={}
            for x,y in sorted(grid(z),key=lambda p:(p[1],p[0])):
                payload=area_tile(year,z,x,y).read_bytes()
                if payload[8:12]!=b"WEBP":raise ValueError(f"Invalid encoded tile {z}/{x}/{y}")
                row=rows.setdefault(str(y),[])
                row.extend((x,out.tell(),len(payload)))
                out.write(payload)
                digest.update(payload)
            index[str(z)]=rows
    building.replace(archive)
    if year in MOSAIC_YEARS:
        index["sourceGrid"]={k:v for r in receipts for k,v in r["sourceGrid"].items()}
    save(destination/"index.json",index)
    land=sum(r["landPixels"] for r in receipts)
    total=sum(r["imagePixels"] for r in receipts)
    primary=sum(r["primaryPixels"] for r in receipts)
    if total/land<.99:raise ValueError(f"Only {total/land:.2%} city photography/satellite coverage in {year}")
    prefix=f"citywide/aerial/{year}/"
    if year in COUNTY_YEARS:
        credit="Cook County GIS · Illinois State Geological Survey"
        source="Cook County annual orthophotography";url=state_url(year);details=[]
    elif year in STATE_NAIP or year in STAC_NAIP:
        credit="USDA National Agriculture Imagery Program";source=credit
        url=state_url(year) if year in STATE_NAIP else STAC+"/collections/naip"
        details=[] if year in STATE_NAIP else [{"id":i["id"],"date":i["properties"]["datetime"][:10],
             "resolutionMeters":i["properties"].get("gsd")} for i,_ in naip_items(year)]
    else:
        credit="Cook County GIS · Copernicus Sentinel-2"
        source="Cook County aerial and 10 m Sentinel-2 satellite imagery";url=f"{COUNTY}/CookOrtho{year}/ImageServer"
        details=satellite_year(year)[1]["items"]
    note=f"{source} covers {total/land:.1%} of Chicago."
    if year in MOSAIC_YEARS:
        note=f"County aerial photographs cover {primary/land:.1%} of Chicago. 10 m same-year satellite imagery covers {(total-primary)/land:.1%}."
    record={"year":year,"bounds":list(city_shape().bounds),"minZoom":MIN_Z,"maxZoom":MAX_Z,
            "tileSize":SIZE,"tileArchive":prefix+"tiles.bin","tileIndex":prefix+"index.json",
            "preview":prefix+"preview.webp","image":prefix+"overview.webp","sourceUrl":url,"credit":credit,
            "source":source,"coverageNote":note,"cityPixels":land,"imagePixels":total,"primaryPixels":primary,
            "totalCoverage":total/land,"primaryCoverage":primary/land,"satelliteCoverage":(total-primary)/land,
            "tileCounts":{str(z):len(grid(z)) for z in range(MIN_Z,MAX_Z+1)},"sourceItems":details,
            "bytes":archive.stat().st_size,"sha256":digest.hexdigest(),
            "chunksSha256":checksum("".join(sorted(r["sourceSha256"] for r in receipts)).encode())}
    save(destination/"coverage.json",record)
    # Only generated tiles below this known scratch directory can be discarded.
    if scratch.resolve()!= (WORK.resolve()/"windows"/str(year)) or read(tag)["year"]!=year:
        raise RuntimeError("Unexpected generated directory")
    shutil.rmtree(scratch)
    if upload:stage(destination,year,True)
    print(f"{year}: {note} Packed {record['bytes']:,} bytes",flush=True)
    return record


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--years",type=int,nargs="+",choices=range(2010,2026),default=[2025,*range(2010,2025)])
    parser.add_argument("--workers",type=int,default=4)
    parser.add_argument("--step",type=int,choices=[2,4,6,8],default=4)
    parser.add_argument("--stage",action="store_true",help="Upload only final display imagery to the private atlas release and evict the local packed binary")
    parser.add_argument("--satellite-only",action="store_true",help="Prepare the cloud-screened 10 m gap fill while native photo windows restore")
    parser.add_argument("--wait-for-originals",action="store_true",help="Wait for an active native-source restoration receipt before assembling each archive year")
    args=parser.parse_args()
    raster_modules()
    for year in args.years:
        if args.satellite_only:
            if year not in MOSAIC_YEARS:raise ValueError("Only the three archive years need satellite gap fills.")
            _,info=satellite_year(year)
            print(year,"cloud-screened background",len(info["items"]),"scenes",flush=True)
            continue
        if args.wait_for_originals and year in MOSAIC_YEARS:
            ready=NATIVE_CACHE/str(year)/"complete.json"
            if not ready.exists():print(year,"waiting for verified County originals",flush=True)
            while not ready.exists():time.sleep(15)
        assemble(year,args.workers,args.step,args.stage)
        if not args.stage:
            records={p.parent.name:read(p) for p in sorted(OUTPUT.glob("*/coverage.json"))}
            save(OUTPUT/"index.json",{"projection":"EPSG:3857","scheme":"xyz","bounds":list(city_shape().bounds),"years":records})


if __name__=="__main__":main()
