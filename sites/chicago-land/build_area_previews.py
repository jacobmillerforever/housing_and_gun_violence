"""Build geographically registered first views from the verified annual aerials."""
import argparse
from collections import OrderedDict
import gzip
import hashlib
import io
import itertools
import json
import math
from pathlib import Path
from urllib.parse import quote

from PIL import Image

from provision_citywide import BUCKET, session


DIST = Path(__file__).resolve().parent / "dist"
BASE = DIST / "citywide/aerial"
PREFIX = "releases/citywide-2010-2025-v1/"
HALF = math.pi * 6378137
CATALOG = json.loads((BASE / "index.json").read_bytes())["years"]
EPOCHS = (2025, 2020, 2015, 2010)
WIDTH = {"groups":192, "wards":320}


def publish(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".building")
    temp.write_bytes(data)
    temp.replace(path)


def projected(bounds):
    w,s,e,n = bounds
    def y(lat):
        return 6378137 * math.asinh(math.tan(math.radians(lat)))
    return (w*HALF/180,y(s),e*HALF/180,y(n))


def sample(image, source, target, size):
    w,s,e,n = source
    tw,ts,te,tn = target
    dx,dy = image.width/(e-w), image.height/(n-s)
    box = ((tw-w)*dx,(n-tn)*dy,(te-w)*dx,(n-ts)*dy)
    return image.transform(size,Image.Transform.EXTENT,box,resample=Image.Resampling.BICUBIC)


def intersects(a,b):
    return a[0]<b[2] and a[2]>b[0] and a[1]<b[3] and a[3]>b[1]


def occupied(index):
    result = {}
    for z,rows in index.items():
        if not z.isdigit():
            continue
        result[z] = {}
        for y,row in rows.items():
            xs = sorted(row[::3])
            runs = []
            for _,items in itertools.groupby(enumerate(xs),lambda p:p[1]-p[0]):
                run = [i[1] for i in items]
                runs.extend((run[0],run[-1]))
            result[z][y] = runs
    return result


class Aerial:
    def __init__(self, year, client, extract=False):
        self.year = year
        self.entry = CATALOG[str(year)]
        index = json.loads((DIST/self.entry["tileIndex"]).read_bytes())
        self.levels = {int(z):{(x,int(y)):(pos,n) for y,row in rows.items()
                       for x,pos,n in zip(row[::3],row[1::3],row[2::3],strict=True)}
                       for z,rows in index.items() if z.isdigit()}
        last_zoom = self.entry["maxZoom"] if extract else 15
        end = max(pos+n for pos,n in self.levels[last_zoom].values())
        url = "https://storage.googleapis.com/storage/v1/b/"+BUCKET+"/o/"+quote(PREFIX+self.entry["tileArchive"],safe="")
        meta = client.get(url,timeout=30)
        meta.raise_for_status()
        meta = meta.json()
        if int(meta["size"])!=self.entry["bytes"]:
            raise ValueError("Archive size has changed")
        gb = client.get(url,params={"alt":"media","generation":meta["generation"]},
                        headers={"Range":f"bytes=0-{end-1}","Accept-Encoding":"identity"},timeout=(20,180))
        gb.raise_for_status()
        if gb.headers.get("Content-Range")!=f"bytes 0-{end-1}/{self.entry['bytes']}" or len(gb.content)!=end:
            raise ValueError("Incomplete annual source prefix")
        self.content = gb.content
        if extract:
            if hashlib.sha256(self.content).hexdigest()!=self.entry["sha256"]:
                raise ValueError("Full archive failed verification")
            for z,tiles in self.levels.items():
                for (x,y),(pos,n) in tiles.items():
                    path = BASE/str(year)/str(z)/str(x)/f"{y}.webp"
                    raw = self.content[pos:pos+n]
                    if raw[:4]!=b"RIFF" or raw[8:12]!=b"WEBP":
                        raise ValueError(f"Invalid source tile {path}")
                    if not path.is_file() or path.read_bytes()!=raw:
                        publish(path,raw)
        self.cache = OrderedDict()
        self.supplements = []
        if edge:=self.entry.get("edge"):
            self.supplements.append((edge["bounds3857"],DIST/edge["navigation"]["medium"],True))
        if gaps:=self.entry.get("gaps"):
            for p in json.loads((DIST/gaps["index"]).read_bytes()):
                self.supplements.append((p["bounds3857"],DIST/p["image"],False))
        print(f"{year}: checked {end:,} original bytes",flush=True)

    def tile(self,z,x,y):
        info = self.levels[z].get((x,y))
        if not info:
            return None
        key=(z,x,y)
        if key in self.cache:
            self.cache.move_to_end(key)
        else:
            pos,n=info
            with Image.open(io.BytesIO(self.content[pos:pos+n])) as image:
                if image.format!="WEBP" or image.size!=(512,512):
                    raise ValueError(f"Unexpected {self.year}/{z}/{x}/{y}")
                self.cache[key] = image.convert("RGBA")
            if len(self.cache)>28:
                self.cache.popitem(last=False)
        return self.cache[key]

    def frame(self,bounds,size):
        w,s,e,n = bounds
        sx,sy = self.entry.get("sourceSampleOffset3857Meters",[0,0])
        # Query the original tile at its sampling offset. Both supplemental
        # mosaics are already registered in the study coordinate system.
        b = (w+sx,s+sy,e+sx,n+sy)
        step = max((e-w)/size[0],(n-s)/size[1])
        z = max(10,min(15,math.ceil(math.log2(2*HALF/(512*step)))))
        span = 2*HALF/(2**z)
        x0 = math.floor((b[0]+HALF)/span)
        y0 = math.floor((HALF-b[3])/span)
        x1 = math.ceil((b[2]+HALF)/span)
        y1 = math.ceil((HALF-b[1])/span)
        # Downsample each tile into the possibly narrow region in one pass.
        # This avoids allocating giant blank rasters for sliver geographies.
        result = Image.new("RGBA",size)
        for x in range(x0,x1):
            for y in range(y0,y1):
                tile = self.tile(z,x,y)
                if tile is None:
                    continue
                left,top = x*span-HALF,HALF-y*span
                image = sample(tile,(left,top-span,left+span,top),b,size)
                result.alpha_composite(image)
        for source,path,over in self.supplements:
            if intersects(source,bounds):
                with Image.open(path) as patch:
                    image = sample(patch.convert("RGBA"),source,bounds,size)
                result = Image.alpha_composite(result,image) if over else Image.alpha_composite(image,result)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("epochs",nargs="*",type=int)
    parser.add_argument("--region-list",type=Path,help="Rebuild only these area IDs (one per line)")
    args = parser.parse_args()
    epochs = args.epochs or EPOCHS
    if any(y not in EPOCHS for y in epochs):
        raise ValueError("Unsupported five-year interval")
    grid = None
    for entry in CATALOG.values():
        cells = occupied(json.loads((DIST/entry["tileIndex"]).read_bytes()))
        if grid is not None and cells!=grid:
            raise ValueError("Annual XYZ grids differ")
        grid = cells
    publish(DIST/"assets/aerial-grid.json",json.dumps(grid,separators=(",",":")).encode())
    regions = []
    requested = set(args.region_list.read_text().split()) if args.region_list else None
    for layer,limit in WIDTH.items():
        geo = gzip.decompress((DIST/f"citywide/geography/{layer}.json.gz").read_bytes())
        for row in json.loads(geo)["areas"]:
            if requested is not None and str(row["id"]) not in requested:
                continue
            summary=DIST/f"citywide/areas/{layer}/{row['id']}.json.gz"
            area=json.loads(gzip.decompress(summary.read_bytes()))
            b = projected(area["bounds"])
            dx,dy = b[2]-b[0],b[3]-b[1]
            scale = limit/max(dx,dy)
            size = (max(1,round(dx*scale)),max(2,2*round(dy*scale/2)))
            regions.append((layer,area["id"],b,size))
    regions.sort(key=lambda item:(int(item[2][0]//1600),int(item[2][1]//1600)))
    client = session()
    for epoch in epochs:
        photos = [Aerial(year,client,extract=year==2025) for year in range(epoch,min(epoch+5,2026))]
        total = count = 0
        for layer,identifier,bounds,size in regions:
            def write(image,first_year):
                path = BASE/"first"/layer/str(first_year)/f"{identifier}.webp"
                if image.getchannel("A").getextrema()==(255,255):
                    image=image.convert("RGB")
                encoded=io.BytesIO()
                image.save(encoded,"WEBP",quality=57,method=1)
                data=encoded.getvalue()
                publish(path,data)
                return len(data)

            if layer=="wards" or len(photos)==1:
                for aerial in photos:
                    total+=write(aerial.frame(bounds,size),aerial.year)
                    count+=1
                continue
            # A two-row gutter keeps WebP chroma from bleeding across years.
            stride = size[1]+2
            sheet = Image.new("RGBA",(size[0],stride*len(photos)))
            for i,aerial in enumerate(photos):
                frame = aerial.frame(bounds,size)
                sheet.paste(frame,(0,i*stride))
                pad=frame.crop((0,size[1]-1,size[0],size[1])).resize((size[0],2))
                sheet.paste(pad,(0,i*stride+size[1]))
            total+=write(sheet,epoch)
            count+=1
        print(f"{epoch}: {count:,} region previews, {total:,} bytes",flush=True)
        del photos


if __name__=="__main__":
    main()
