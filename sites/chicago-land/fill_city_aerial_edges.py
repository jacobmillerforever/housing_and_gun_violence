"""Fill the part of O'Hare outside the historic Cook County aerial footprint."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import io
import math

import numpy as np
from PIL import Image

from build_city_aerials import HALF, MAX_Z, OUTPUT, REGION, SIZE, STATE, bounds, cloud_upload, encode, grid, mask, response
from city_aerial_sources import MERCATOR, checksum, read, save
from verify_city_aerials import PREFIX, api, client

DUPAGE="https://gis.dupageco.org/arcgis/rest/services"
AIRPORT=(-87.944,41.949,-87.916,41.999)


def fetch_tile(session,year,entry,row,x,y):
    p=next(i for i in range(0,len(row),3) if row[i]==x)
    offset,n=row[p+1:p+3]
    archive=OUTPUT/str(year)/"tiles.bin"
    if archive.exists():
        with archive.open("rb") as blob:blob.seek(offset);data=blob.read(n)
    else:
        r=session.get(api(year,"tiles.bin"),params={"alt":"media"},headers={"Range":f"bytes={offset}-{offset+n-1}"},timeout=55)
        r.raise_for_status()
        if r.status_code!=206 or r.headers.get("Content-Range")!=f"bytes {offset}-{offset+n-1}/{entry['bytes']}":
            raise ValueError("Incorrect original imagery range")
        data=r.content
    with Image.open(io.BytesIO(data)) as src:return np.array(src.convert("RGBA").getchannel("A"))>127


def paint_overview(path,patch,b):
    image=Image.open(path).convert("RGBA")
    w,s,e,n=REGION.bounds;dx=image.width/(e-w);dy=image.height/(n-s)
    x0,y0=round((b[0]-w)*dx),round((n-b[3])*dy)
    x1,y1=round((b[2]-w)*dx),round((n-b[1])*dy)
    overlay=patch.resize((x1-x0,y1-y0),Image.Resampling.LANCZOS)
    image.alpha_composite(overlay,dest=(x0,y0))
    return image


def build(year,stage):
    d=OUTPUT/str(year)
    session=client()
    names=("edge-photo.webp","edge-thumb.webp","edge-preview.webp","edge-overview.webp","edge.json")
    if all((d/name).is_file() for name in names):
        existing=read(d/"edge.json")
        if existing["sha256"]!=checksum((d/"edge-photo.webp").read_bytes()):raise ValueError("Changed airport supplement")
        if stage:
            for name in names:cloud_upload(session,d/name,f"{PREFIX}/{year}/{name}")
        return
    record=read(d/"coverage.json")
    idx=read(d/"index.json")[str(MAX_Z)]
    w,s,e,n=MERCATOR.transform_bounds(*AIRPORT);span=2*HALF/(2**MAX_Z)
    west,east=math.floor((w+HALF)/span),math.ceil((e+HALF)/span)-1
    north,south=math.floor((HALF-n)/span),math.ceil((HALF-s)/span)-1
    nw,se=bounds(MAX_Z,west,north),bounds(MAX_Z,east,south)
    b=(nw[0],se[1],se[2],nw[3])
    width,height=(east-west+1)*SIZE,(south-north+1)*SIZE
    if year in (2010,2013):
        url=f"{DUPAGE}/Imagery_{year}_Service/ImageServer"; source="DuPage County aerial photography"
    else:
        if year not in (2011,2012,2014,2015):raise ValueError(f"No airport supplement needed in {year}")
        url=f"{STATE}/IL_NAIP_{year}/ImageServer";source="USDA NAIP aerial photography"
    rgb=Image.new("RGBA",(width,height))
    missing=np.zeros((height,width),dtype=bool)

    def window(pair):
        x,y=pair;tb=bounds(MAX_Z,x,y)
        needed=mask(tb,SIZE,SIZE) & ~fetch_tile(session,year,record,idx[str(y)],x,y)
        result=None
        if needed.any():
            params={"f":"image","format":"png32","size":f"{SIZE},{SIZE}","bboxSR":3857,"imageSR":3857,
                    "bbox":",".join(f"{v:.6f}" for v in tb),"adjustAspectRatio":"false",
                    "interpolation":"RSP_BilinearInterpolation","bandIds":"0,1,2"}
            data=response(url+"/exportImage",params).content
            with Image.open(io.BytesIO(data)) as im:result=im.convert("RGBA")
            if result.size!=(SIZE,SIZE):raise ValueError("Mis-sized supplementary photo")
        return x,y,needed,result

    keys=[(x,y) for x in range(west,east+1) for y in range(north,south+1) if (x,y) in grid(MAX_Z)]
    with ThreadPoolExecutor(4) as pool:
        for x,y,needed,pic in pool.map(window,keys):
            col,row=(x-west)*SIZE,(y-north)*SIZE
            missing[row:row+SIZE,col:col+SIZE]=needed
            if pic is not None:rgb.paste(pic,(col,row))
    alpha=missing & (np.array(rgb.getchannel("A"))>127)
    if not alpha.any():
        print(year,"no additional airport pixels",flush=True);return
    rgb.putalpha(Image.fromarray(alpha.astype(np.uint8)*255))
    prefix=f"citywide/aerial/{year}/"
    # Keep the screening rectangle exactly on the same Web Mercator lattice as the
    # primary tiles. Transparent pixels can never cover an existing photo.
    encode(d/"edge-photo.webp",rgb)
    tiny=rgb.resize((260,round(260*height/width)),Image.Resampling.LANCZOS)
    encode(d/"edge-thumb.webp",tiny,64)
    for name in ("preview","overview"):
        encode(d/f"edge-{name}.webp",paint_overview(d/f"{name}.webp",rgb,b),65 if name=="preview" else 74)
    info={"source":source,"sourceUrl":url,"captureYear":year,"dates":[],"region":"Western O’Hare, Ward 41",
          "bounds3857":list(b),"image":prefix+"edge-photo.webp","thumb":prefix+"edge-thumb.webp",
          "cityPreview":prefix+"edge-preview.webp","cityOverview":prefix+"edge-overview.webp",
          "pixels":int(alpha.sum()),"cityCoverage":float(alpha.sum())/record["cityPixels"],
          "missingPixelsInsideFrame":int(missing.sum()),"sha256":checksum((d/"edge-photo.webp").read_bytes())}
    save(d/"edge.json",info)
    if stage:
        for name in names:
            cloud_upload(session,d/name,f"{PREFIX}/{year}/{name}")
    print(year,source,info["pixels"],"additional ground pixels;",f'{info["cityCoverage"]:.4%} of Chicago',flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--years",nargs="+",type=int,choices=range(2010,2016),required=True)
    parser.add_argument("--stage",action="store_true")
    args=parser.parse_args()
    for year in args.years:build(year,args.stage)
