"""Verify completed private display archives and consolidate the small citywide manifest."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import hashlib
import io
import json
import math
from pathlib import Path
import re
import sys
from urllib.parse import quote

import numpy as np
from PIL import Image
from shapely.geometry import Polygon, shape
import shapely

from build_city_aerials import (COUNTY_YEARS, HALF, MAX_Z, MIN_Z, OUTPUT, REGION, SIZE, STATE_NAIP,
                               STAC_NAIP, WORK, bounds, catalog, grid, mask, response, state_url)
from city_aerial_sources import MERCATOR, ROOT, checksum, city_shape, raster_modules, read, save

BUCKET="chicagolotbylot-atlas-prod"
PREFIX="releases/citywide-2010-2025-v1/citywide/aerial"
# Different land uses, sources, parts of the city and conditions at its perimeter.
CONTROLS={"O'Hare":(-87.899,41.977),"Rogers Park":(-87.674,42.009),"Austin":(-87.762,41.896),
          "Loop":(-87.631,41.884),"North Lawndale":(-87.718,41.860),"Woodlawn":(-87.605,41.779),
          "South Chicago":(-87.552,41.747),"Roseland":(-87.632,41.699),"Garfield Ridge":(-87.778,41.785)}


def client():
    from provision_citywide import session
    return session()


def api(year,name):
    return "https://storage.googleapis.com/storage/v1/b/"+BUCKET+"/o/"+quote(f"{PREFIX}/{year}/{name}",safe="")


def download(session,year,name):
    meta=session.request("GET",api(year,name),params={"fields":"generation,md5Hash,size"},timeout=(10,40))
    meta.raise_for_status()
    obj=meta.json()
    r=session.request("GET",api(year,name),params={"generation":obj["generation"],"alt":"media"},timeout=(10,60))
    r.raise_for_status()
    if len(r.content)!=int(obj["size"]) or base64.b64encode(hashlib.md5(r.content).digest()).decode()!=obj["md5Hash"]:
        raise ValueError(f"Changed small object {year}/{name}")
    return r.content


def acquisitions(year):
    cache=WORK/"provenance"/f"{year}.json"
    if cache.exists():return read(cache)
    if year in COUNTY_YEARS:
        j=response(state_url(year),{"f":"json"}).json()
        if j.get("serviceDataType") not in ("esriImageServiceDataTypeGeneric","esriImageServiceDataTypeRGB"):
            if not j.get("pixelSizeX"):raise ValueError(f"Missing state photography metadata for {year}")
        result={"provider":"Cook County GIS via Illinois State Geological Survey","captureYear":year,
                "sourceResolutionMeters":0.1524,"captureDatePrecision":"year","catalogUrl":state_url(year)}
    elif year in STATE_NAIP:
        # ImageServer takes the spatialReference inside the geometry object. Supplying
        # only inSR returns photos elsewhere in Illinois on some of the archived services.
        w,s,e,n=REGION.bounds
        rect={"xmin":w,"ymin":s,"xmax":e,"ymax":n,"spatialReference":{"wkid":3857}}
        args={"f":"json","geometry":json.dumps(rect),"geometryType":"esriGeometryEnvelope","spatialRel":"esriSpatialRelIntersects",
              "where":"Category=1","outFields":"Name,LowPS","outSR":3857,"returnGeometry":"true"}
        page=response(state_url(year)+"/query",args).json()
        if page.get("exceededTransferLimit") or not page.get("features"):raise ValueError(f"Incomplete {year} footprint catalog")
        items=[]
        for f in page["features"]:
            if not any(REGION.intersects(Polygon(ring)) for ring in f["geometry"]["rings"]):continue
            name=f["attributes"]["Name"]
            match=re.search(rf"_({year}\d{{4}})(?:_|$)",name)
            if not match:raise ValueError(f"Missing acquisition date for {name}")
            day=match.group(1)
            items.append({"name":name,"date":f"{day[:4]}-{day[4:6]}-{day[6:]}","gsd":round(f["attributes"]["LowPS"],3)})
        dates=sorted({a["date"] for a in items})
        result={"provider":"USDA NAIP via Illinois State Geological Survey","captureDates":dates,"captureYear":year,
                "sourceResolutionMeters":sorted({i["gsd"] for i in items}),"imageCount":len(items),"items":items,
                "catalogUrl":state_url(year)}
    elif year in STAC_NAIP:
        area=city_shape()
        items=[{"name":i["id"],"date":i["properties"]["datetime"][:10],"gsd":i["properties"]["gsd"]}
               for i in catalog("naip",year) if area.intersects(shape(i["geometry"]))]
        if not items or not all(i["date"].startswith(str(year)+"-") for i in items):raise ValueError("Wrong image date")
        result={"provider":"USDA National Agriculture Imagery Program","captureYear":year,
                "captureDates":sorted({i["date"] for i in items}),"sourceResolutionMeters":sorted({i["gsd"] for i in items}),
                "imageCount":len(items),"items":items,"catalogUrl":"https://planetarycomputer.microsoft.com/dataset/naip"}
    else:
        result={"provider":"Cook County GIS and Copernicus Sentinel-2","captureYear":year,"sourceResolutionMeters":[.1524,10],
                "countyCaptureDatePrecision":"year","satelliteDates":"See the contributing scenes in the annual coverage receipt."}
    save(cache,result)
    return result


def airport_dates(year,edge):
    if edge.get("dates") or "NAIP" not in edge["source"]:return edge.get("dates",[])
    path=WORK/"airport-dates"/f"{year}.json"
    if path.exists():return read(path)
    w,s,e,n=edge["bounds3857"]
    r=response(edge["sourceUrl"]+"/query",{"f":"json","where":"Category=1","outFields":"Name",
               "geometryType":"esriGeometryEnvelope","spatialRel":"esriSpatialRelIntersects","returnGeometry":"false",
               "geometry":json.dumps({"xmin":w,"ymin":s,"xmax":e,"ymax":n,"spatialReference":{"wkid":3857}})})
    dates=set()
    for feat in r.json().get("features",[]):
        m=re.search(rf"_({year}\d{{4}})(?:_|$)",feat["attributes"]["Name"])
        if m:
            d=m.group(1);dates.add(f"{d[:4]}-{d[4:6]}-{d[6:]}")
    if not dates:raise ValueError(f"Could not establish {year} airport NAIP dates")
    save(path,sorted(dates));return sorted(dates)


def date_range(dates):
    days=sorted(date.fromisoformat(d) for d in dates)
    first,last=days[0],days[-1]
    end=f"{last.strftime('%b')} {last.day}, {last.year}"
    return end if first==last else f"{first.strftime('%b')} {first.day}–{end}"


def staged_supplement(year,path):
    marker=WORK/"verified-supplements"/str(year)/path.name
    digest=checksum(path.read_bytes())
    if marker.exists() and read(marker)["sha256"]==digest:return True
    s=client()
    res=s.get(api(year,path.name),params={"fields":"generation,md5Hash"},timeout=30)
    if res.status_code==404:return False
    res.raise_for_status()
    if res.json()["md5Hash"]!=base64.b64encode(hashlib.md5(path.read_bytes()).digest()).decode():
        raise ValueError(f"Unmatched satellite supplement index in {year}")
    save(marker,{"sha256":digest,"generation":res.json()["generation"]})
    return True


def verify(year):
    s=client()
    dest=OUTPUT/str(year)
    dest.mkdir(parents=True,exist_ok=True)
    for name in ("coverage.json","index.json","preview.webp","overview.webp"):
        payload=download(s,year,name)
        (dest/name).write_bytes(payload)
    record=read(dest/"coverage.json")
    idx=read(dest/"index.json")
    if record["year"]!=year or record["totalCoverage"]<.99 or record["primaryCoverage"]>record["totalCoverage"]:
        raise ValueError(f"Invalid area or year in {year} record")
    meta=s.request("GET",api(year,"tiles.bin"),params={"fields":"size,generation,md5Hash"},timeout=30)
    meta.raise_for_status()
    obj=meta.json()
    size=int(obj["size"])
    stop=0
    for z in range(MIN_Z,MAX_Z+1):
        keys=set()
        for sy,row in sorted(idx[str(z)].items(),key=lambda i:int(i[0])):
            if len(row)%3:raise ValueError("Invalid offset index")
            for x,start,length in zip(row[0::3],row[1::3],row[2::3]):
                if start!=stop or length<25:raise ValueError("Discontinuous tile byte range")
                stop=start+length
                keys.add((x,int(sy)))
        if keys!=grid(z):raise ValueError(f"Tiles do not cover boundary in {year}/{z}")
    if stop!=size or size!=record["bytes"]:raise ValueError("Archive size mismatch")
    samples={}
    span=2*HALF/(2**MAX_Z)
    for location,point in CONTROLS.items():
        mx,my=MERCATOR.transform(*point)
        x,y=math.floor((mx+HALF)/span),math.floor((HALF-my)/span)
        row=idx[str(MAX_Z)][str(y)]
        pos=next(i for i in range(0,len(row),3) if row[i]==x)
        start,length=row[pos+1:pos+3];end=start+length-1
        r=s.request("GET",api(year,"tiles.bin"),params={"alt":"media","generation":obj["generation"]},
                    headers={"Range":f"bytes={start}-{end}"},timeout=(10,45))
        r.raise_for_status()
        if r.status_code!=206 or r.headers.get("Content-Range")!=f"bytes {start}-{end}/{size}" or len(r.content)!=length:
            raise ValueError("Archive does not support exact tile range")
        with Image.open(io.BytesIO(r.content)) as im:
            if im.format!="WEBP" or im.size!=(SIZE,SIZE):raise ValueError("Unusable image tile")
            a=np.array(im.convert("RGBA"));w,_,_,n=bounds(MAX_Z,x,y)
            col=int((mx-w)/span*SIZE);line=int((n-my)/span*SIZE)
            if a[line,col,3]<128 or a[:,:,0][a[:,:,3]>127].std()<2:
                raise ValueError(f"Blank image at {location} in {year}")
        samples[location]=checksum(r.content)
    daily=acquisitions(year)
    overview=(dest/"overview.webp").read_bytes()
    preview=(dest/"preview.webp").read_bytes()
    for payload,expected_width in [(preview,580),(overview,1350)]:
        with Image.open(io.BytesIO(payload)) as im:
            if im.format!="WEBP" or im.width!=expected_width:raise ValueError("Invalid annual overview")
    check={"year":year,"size":size,"generation":obj["generation"],"md5":obj["md5Hash"],
           "previewSha256":checksum(preview),"overviewSha256":checksum(overview),"sampleSha256":samples,
           "source":daily,"totalCoverage":record["totalCoverage"],"primaryCoverage":record["primaryCoverage"]}
    save(WORK/"verified"/f"{year}.json",check)
    print(f"{year}: {record['coverageNote']} {size:,} bytes, {len(samples)} verified parcel/neighborhood ranges.",flush=True)
    return record,check


def ward_coverage(year,annual):
    """Independent ward checks on a 26 m sample grid; retain counts and rate bounds."""
    photo=np.array(Image.open(OUTPUT.parent.parent/annual["image"]).convert("RGBA"))
    height,width=photo.shape[:2]
    ri=raster_modules()
    from rasterio.features import rasterize
    w,s,e,n=REGION.bounds
    transform=ri.transform.from_bounds(w,s,e,n,width,height)
    wards=read(ROOT/"data/raw/plot_review_geography_v1/ward_rows.json")
    geometries=[(shapely.transform(shape(v["the_geom"]),MERCATOR.transform,interleaved=False),int(v["ward"])) for v in wards]
    grid_wards=rasterize(geometries,out_shape=(height,width),transform=transform,dtype="uint8")
    grid_wards[~mask(REGION.bounds,width,height)]=0
    present=photo[:,:,3]>127
    codes=np.ones((height,width),dtype=np.uint8)
    src=read(OUTPUT/year/"index.json").get("sourceGrid")
    if src:
        codes[:]=0
        span=2*HALF/(2**MAX_Z)
        ix=w+(np.arange(width)+.5)*(e-w)/width
        iy=n-(np.arange(height)+.5)*(n-s)/height
        tx=np.floor((ix+HALF)/span).astype(int);ty=np.floor((HALF-iy)/span).astype(int)
        for key,item in src.items():
            x,y=map(int,key.split("/"));col=np.where(tx==x)[0];row=np.where(ty==y)[0]
            if not len(col) or not len(row):continue
            if isinstance(item,int):
                codes[np.ix_(row,col)]=item
            else:
                flags=np.unpackbits(np.frombuffer(base64.b64decode(item),dtype="uint8")).reshape(2,32,32)
                cx=np.clip(np.floor(((ix[col]+HALF)/span-x)*32).astype(int),0,31)
                cy=np.clip(np.floor(((HALF-iy[row])/span-y)*32).astype(int),0,31)
                cells=flags[0]+2*flags[1]
                codes[np.ix_(row,col)]=cells[np.ix_(cy,cx)]
        if annual.get("gaps"):
            original=np.array(Image.open(OUTPUT/year/"overview.webp").convert("RGBA"))[:,:,3]>127
            codes[present&~original]=2
    out={}
    for ward in range(1,51):
        cells=grid_wards==ward
        visible=cells&present
        out[str(ward)]={"samplePoints":int(cells.sum()),"withImage":int(visible.sum())}
        if src:
            out[str(ward)].update(county=int((visible&(codes==1)).sum()),satellite=int((visible&(codes==2)).sum()),
                                  sourceBoundary=int((visible&(codes==3)).sum()))
    save(WORK/"ward-coverage"/f"{year}.json",{"gridWidth":width,"gridHeight":height,
         "groundPixelMeters":round((e-w)/width*math.cos(math.radians(41.86)),2),"cityClipped":True,"wards":out})


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--years",type=int,nargs="+",default=list(range(2010,2026)))
    parser.add_argument("--sources-only",action="store_true")
    parser.add_argument("--available",action="store_true",help="Verify newly completed annual objects in the private release")
    parser.add_argument("--fill-edges",action="store_true",help="Stage small same-year supplements for verified gaps around western O'Hare")
    args=parser.parse_args()
    if args.sources_only:
        with ThreadPoolExecutor(3) as pool:
            for info in pool.map(acquisitions,args.years):
                print(info["captureYear"],info["provider"],info.get("captureDates",[]),flush=True)
        return
    years=args.years
    if args.available:
        session=client()
        params={"prefix":PREFIX+"/","fields":"nextPageToken,items(name)","maxResults":1000}
        names=set()
        while True:
            r=session.get(f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o",params=params,timeout=35)
            r.raise_for_status()
            page=r.json()
            names.update(v["name"] for v in page.get("items",[]))
            if not page.get("nextPageToken"):break
            params["pageToken"]=page["nextPageToken"]
        years=[y for y in years if f"{PREFIX}/{y}/coverage.json" in names]
    for year in years:
        receipt=WORK/"verified"/f"{year}.json"
        if not args.available or not receipt.exists():verify(year)
        if args.fill_edges and year in COUNTY_YEARS and read(receipt)["totalCoverage"]<.9995:
            edge=OUTPUT/str(year)/"edge.json"
            if not edge.exists() or not staged_supplement(year,edge):
                from fill_city_aerial_edges import build
                build(year,True)
    checked={p.stem:read(p) for p in sorted((WORK/"verified").glob("*.json"))}
    photos={year:read(OUTPUT/year/"coverage.json") for year in checked}
    if len({v["overviewSha256"] for v in checked.values()})!=len(checked):raise ValueError("Duplicate annual aerial")
    for year,rec in photos.items():
        items=rec.pop("sourceItems",[])
        if rec["satelliteCoverage"] and items:
            rec["satelliteDates"]=sorted({item["date"] for item in items})
        src=checked[year]["source"]
        rec.update({k:src[k] for k in ("captureYear","captureDates","sourceResolutionMeters") if k in src})
        if int(year) in STATE_NAIP|STAC_NAIP:
            ground=src["sourceResolutionMeters"][0]
            rec["coverageNote"]=(f"USDA aerial photographs cover {rec['totalCoverage']:.1%} of Chicago. "
                    f"Chicago flights, {date_range(src['captureDates'])} ({ground:g} m source pixels).")
        if "sourceGrid" in rec:rec.pop("sourceGrid")
        rec["previewSha256"]=checked[year]["previewSha256"]
        rec["imageSha256"]=checked[year]["overviewSha256"]
        alignment=WORK/("usda-alignment" if int(year) in STATE_NAIP else "alignment")/f"{year}.json"
        if int(year) in COUNTY_YEARS|STATE_NAIP and alignment.exists():
            controls=[r for r in read(alignment).values() if "sourceSampleOffset3857Meters" in r and r["subpixelCorrelation"]>.9]
            if len(controls)>=6:
                shift=np.median([r["sourceSampleOffset3857Meters"] for r in controls],axis=0)
                if max(abs(shift))>.25:
                    rec["sourceSampleOffset3857Meters"]=[round(float(v),3) for v in shift]
                    rec["registrationControlCount"]=len(controls)
        edge_file=OUTPUT/year/"edge.json"
        if edge_file.exists() and staged_supplement(year,edge_file):
            edge=read(edge_file)
            edge_img=OUTPUT/year/"edge-photo.webp"
            if (edge["captureYear"]!=int(year) or edge["sha256"]!=checksum(edge_img.read_bytes())
                    or edge["pixels"]>rec["cityPixels"]-rec["imagePixels"]):
                raise ValueError(f"Inconsistent supplemental photography for {year}")
            for name in ("edge-photo.webp","edge-thumb.webp","edge-preview.webp","edge-overview.webp"):
                if not (OUTPUT/year/name).exists():raise FileNotFoundError(name)
            rec["edge"]=edge
            rec["edge"]["dates"]=airport_dates(year,edge)
            navigation=OUTPUT/year/"edge-navigation-v1.json"
            if navigation.exists() and staged_supplement(year,navigation):
                nav=read(navigation)
                if (nav["sourceSha256"]!=edge["sha256"] or nav["pixels"]!=edge["pixels"]
                        or nav["indexSha256"]!=checksum((OUTPUT/year/"edge-tile-index-v1.json").read_bytes())
                        or nav["mediumSha256"]!=checksum((OUTPUT/year/"edge-medium-v1.webp").read_bytes())):
                    raise ValueError(f"Changed airport navigation geometry in {year}")
                rec["edge"]["navigation"]=nav
            rec["preview"]=edge["cityPreview"]
            rec["image"]=edge["cityOverview"]
            rec["previewSha256"]=checksum((OUTPUT/year/"edge-preview.webp").read_bytes())
            rec["imageSha256"]=checksum((OUTPUT/year/"edge-overview.webp").read_bytes())
            rec["packedImagePixels"]=rec["imagePixels"]
            rec["imagePixels"]+=edge["pixels"]
            rec["totalCoverage"]=rec["imagePixels"]/rec["cityPixels"]
            rec["coverageNote"]=(f"Cook County photographs cover {rec['primaryCoverage']:.1%} of Chicago. "
                f"{edge['source']} covers {edge['cityCoverage']:.1%} in western O’Hare.")
            if rec["totalCoverage"]<.9995:
                rec["coverageNote"]+=f" Imagery is unavailable for {1-rec['totalCoverage']:.1%}."
        extras=OUTPUT/year/"gap.json"
        if extras.exists() and staged_supplement(year,extras):
            gap=read(extras);patches=read(OUTPUT/year/"gap-index.json")
            if (gap["year"]!=int(year) or sum(p["pixels"] for p in patches)!=gap["pixels"]
                    or gap["pixels"]>rec["cityPixels"]-rec["imagePixels"]):
                raise ValueError("Supplemental satellite count disagrees with primary photographs")
            rec["gaps"]=gap
            rec["satelliteDates"]=sorted(set(rec["satelliteDates"]+gap["dates"]))
            rec["preview"]=gap["cityPreview"];rec["image"]=gap["cityOverview"]
            rec["previewSha256"]=checksum((OUTPUT/year/"gap-preview.webp").read_bytes())
            rec["imageSha256"]=checksum((OUTPUT/year/"gap-overview.webp").read_bytes())
            rec["packedImagePixels"]=rec["imagePixels"]
            rec["imagePixels"]+=gap["pixels"]
            rec["totalCoverage"]=rec["imagePixels"]/rec["cityPixels"]
            rec["satelliteCoverage"]=(rec["imagePixels"]-rec["primaryPixels"])/rec["cityPixels"]
        if rec.get("satelliteDates"):
            rec["satelliteSourceUrl"]="https://planetarycomputer.microsoft.com/dataset/sentinel-2-l2a"
            rec["satelliteSceneClassesRetained"]=[2,4,5,6,7]
            rec["coverageNote"]=(f"County photographs cover {rec['primaryCoverage']:.1%} of Chicago. "
                    f"10 m Sentinel-2 imagery fills {rec['satelliteCoverage']:.1%} "
                    f"({date_range(rec['satelliteDates'])}).")
            missing=1-rec["totalCoverage"]
            if missing>.00001:
                share="less than 0.01%" if missing<.0001 else f"{missing:.2%}"
                rec["coverageNote"]+=f" Clear imagery is unavailable for {share}."
        coverage_path=WORK/"ward-coverage"/f"{year}.json"
        if (not coverage_path.exists() or not read(coverage_path).get("cityClipped")
                or coverage_path.stat().st_mtime<(OUTPUT.parent.parent/rec["image"]).stat().st_mtime):
            ward_coverage(year,rec)
        if rec["satelliteCoverage"]:
            sample=read(coverage_path)
            rec["coverageSampleGroundMeters"]=sample["groundPixelMeters"]
            rec["coverageByWard"]={wid:{kind:round(row[kind]/row["samplePoints"],4)
                for kind in ("county","satellite","sourceBoundary")} for wid,row in sample["wards"].items()}
    save(OUTPUT/"index.json",{"projection":"EPSG:3857","scheme":"xyz","bounds":list(city_shape().bounds),"years":photos})


if __name__=="__main__":main()
