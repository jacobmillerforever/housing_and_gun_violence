"""Compare finished county photos with original study pixels in independent city areas."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import io
import math

import numpy as np
from PIL import Image
from pyproj import Transformer

from build_city_aerials import COUNTY_YEARS, HALF, MAX_Z, OUTPUT, SIZE, bounds
from city_aerial_sources import MOSAIC_YEARS, TILES, WORK, checksum, raster_modules, read, save
from verify_city_aerials import CONTROLS, api, client

NATIVE=Transformer.from_crs(4326,3435,always_xy=True)
MERC=Transformer.from_crs(3435,3857,always_xy=True)


def compare(year):
    ri=raster_modules()
    from rasterio.warp import reproject
    from scipy.ndimage import map_coordinates
    from scipy.optimize import minimize
    session=client()
    idx=read(OUTPUT/str(year)/"index.json")[str(MAX_Z)]
    sources={tuple(map(int,p.stem.split("_"))):p for p in (TILES/str(year)).glob("*.jpg")}
    span=2*HALF/(2**MAX_Z)

    def sample(control):
        name,point=control
        px,py=NATIVE.transform(*point)
        a,b=min(sources,key=lambda k:(k[0]+.5-px/1024)**2+(k[1]+.5-py/1024)**2)
        mx,my=MERC.transform((a+.5)*1024,(b+.5)*1024)
        x,y=math.floor((mx+HALF)/span),math.floor((HALF-my)/span)
        row=idx.get(str(y),[])
        pos=next((i for i in range(0,len(row),3) if row[i]==x),None)
        if pos is None:return name,None
        offset,length=row[pos+1:pos+3]
        res=session.get(api(year,"tiles.bin"),params={"alt":"media"},
                        headers={"Range":f"bytes={offset}-{offset+length-1}"},timeout=45)
        res.raise_for_status()
        if res.status_code!=206 or len(res.content)!=length:raise ValueError("Invalid range")
        with Image.open(io.BytesIO(res.content)) as im:shown=np.array(im.convert("LA"))
        path=sources[a,b]
        raw=path.read_bytes()
        if checksum(raw)!=read(path.with_suffix(".jpg.request.json"))["sha256"]:raise ValueError("Changed original photo")
        with Image.open(io.BytesIO(raw)) as im:native=np.array(im.convert("L"))
        exact=np.zeros((SIZE,SIZE),dtype=np.uint8)
        reproject(native,exact,src_crs="EPSG:3435",dst_crs="EPSG:3857",
                  src_transform=ri.transform.from_origin(a*1024,(b+1)*1024,.5,.5),
                  dst_transform=ri.transform.from_bounds(*bounds(MAX_Z,x,y),SIZE,SIZE),resampling=ri.enums.Resampling.average)
        valid=(exact[4:-4:2,4:-4:2]>2)&(shown[4:-4:2,4:-4:2,1]>220)
        target=exact[4:-4:2,4:-4:2][valid].astype("float32")
        if len(target)<300 or target.std()<6:return name,None
        scores={}
        for dx in range(-3,4):
            for dy in range(-3,4):
                actual=shown[4+dy:SIZE-4+dy:2,4+dx:SIZE-4+dx:2,0][valid]
                scores[dx,dy]=float(np.corrcoef(actual,target)[0,1])
        best=max(scores,key=scores.get)
        rows,cols=np.nonzero(valid);rows=rows*2+4;cols=cols*2+4
        gray=shown[:,:,0].astype("float32")
        def error(offset):
            candidates=map_coordinates(gray,[rows+offset[1],cols+offset[0]],order=1,prefilter=False)
            return 1-np.corrcoef(candidates,target)[0,1]
        optimum=minimize(error,best,method="Powell",bounds=[(v-1,v+1) for v in best],
                         options={"xtol":.005,"ftol":1e-7,"maxiter":5})
        dx,dy=optimum.x
        return name,{"sourceTile":f"{a}_{b}","bestOffsetPixels":list(best),
                     "bestCorrelation":round(scores[best],4),"zeroOffsetCorrelation":round(scores[0,0],4),
                     "sourceSampleOffset3857Meters":[round(dx*span/SIZE,3),round(-dy*span/SIZE,3)],
                     "subpixelCorrelation":round(1-float(optimum.fun),4),
                     "samplePixels":len(target)}

    with ThreadPoolExecutor(3) as pool:points={k:v for k,v in pool.map(sample,CONTROLS.items()) if v}
    if len(points)<6 or sum(v["bestCorrelation"]>.75 for v in points.values())<len(points)*.75:
        raise ValueError(f"Study vs. annual photograph alignment needs review in {year}: {points}")
    if year in MOSAIC_YEARS:
        median=np.median([v["sourceSampleOffset3857Meters"] for v in points.values()],axis=0)
        if max(abs(median))>.3:raise ValueError(f"Unexpected displacement from original county photos in {year}: {median}")
    save(WORK/"alignment"/f"{year}.json",points)
    print(year,[(k,r["bestOffsetPixels"],r["bestCorrelation"]) for k,r in points.items()],flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--years",nargs="+",type=int,choices=sorted(COUNTY_YEARS|set(MOSAIC_YEARS)),required=True)
    for year in parser.parse_args().years:compare(year)
