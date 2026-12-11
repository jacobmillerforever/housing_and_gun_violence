"""Select, verify, and tile north-up Cook County context photographs for Ward 27."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import argparse
import hashlib
import heapq
import io
import json
import math
import time
import zipfile

import numpy as np
from PIL import Image, ImageChops, ImageDraw
import pyarrow.parquet as pq
from pyproj import Transformer
import shapely

from build_pilot_media import ROOT, TABLES, TILES, tile as native_tile
from build_ward_aerials import WIDTH, shape_and_frame
from build_ward_evidence import WARD, configure_archive_reader, read


CACHE = ROOT / "tmp/atlas-ward27/context"
DETAIL = WARD / "detail"
TO_LOCAL = Transformer.from_crs(3857,3435,always_xy=True)
TO_MERC = Transformer.from_crs(3435,3857,always_xy=True)
STEP = 1.05  # Mercator metres per pixel, approximately 0.78 m on the ground.
TILE = 512


def native_plan(years):
    geom, _, _ = shape_and_frame()
    shape = shapely.transform(geom,Transformer.from_crs(4326,3435,always_xy=True).transform,interleaved=False)
    w,s,e,n=shape.bounds
    grid={f"{x}_{y}" for x in range(int(w//1024),math.ceil(e/1024)) for y in range(int(s//1024),math.ceil(n/1024))
          if shapely.box(x*1024,y*1024,(x+1)*1024,(y+1)*1024).intersects(shape)}
    drive=set(pq.read_table(TABLES/"images/source_tiles.parquet",columns=["key"]).column(0).to_pylist())
    inventory=ROOT/"tmp/ward27-cloud-tiles.json"
    cloud=json.loads(inventory.read_bytes()) if inventory.is_file() else {}
    return {year:{key for key in grid if (TILES/str(year)/(key+".jpg")).is_file() or
                  (CACHE.parent/"source-thumbnails"/str(year)/(key+".json")).is_file() or
                  f"{year}/{key}.jpg" in drive or key+".jpg" in cloud.get(str(year),{})} for year in years}


def select_year(year, ids, crops, native):
    cols = ["plot_id", "wide_left", "wide_bottom", "wide_side"]
    filters = [("plot_id","in",ids)]
    annual = pq.read_table(TABLES/f"annual/plots_{year}.parquet", columns=cols, filters=filters).to_pandas()
    pointers = pq.read_table(TABLES/f"images/committed_{year}.parquet", filters=filters, columns=[
        "plot_id","wide_available","wide_bucket","wide_generation","wide_archive_object","wide_member","wide_image_sha256"]).to_pandas()
    scenes = annual.merge(pointers, validate="one_to_one").set_index("plot_id").loc[ids]
    if not scenes.wide_available.all():
        raise ValueError("A selected ward plot lacks a documented wide source.")
    x,y,s = scenes.wide_left.to_numpy(),scenes.wide_bottom.to_numpy(),scenes.wide_side.to_numpy()
    source = shapely.box(x,y,x+s,y+s)
    rect = np.array([crops[plot][year-2010] for plot in ids]).T
    # A Mercator-aligned inspection square rotates slightly on the State Plane grid.
    west,south,east,north = rect
    corners = [TO_LOCAL.transform(a,b) for a,b in [(west,south),(west,north),(east,south),(east,north)]]
    coordinates=np.asarray(corners)
    lo,hi=coordinates.min(axis=0),coordinates.max(axis=0)
    targets = shapely.box(lo[0],lo[1],hi[0],hi[1])
    needed=set()
    for i in range(len(ids)):
        xs=range(math.floor(lo[0,i]/1024),math.ceil(hi[0,i]/1024))
        ys=range(math.floor(lo[1,i]/1024),math.ceil(hi[1,i]/1024))
        if any(f"{x}_{y}" not in native for x in xs for y in ys):
            needed.add(i)
    a,b=shapely.STRtree(source).query(targets,predicate="covered_by")
    cover=[set() for _ in source]
    for target,idx in zip(a,b):
        # Avoid trading away resolution for a very large institutional-parcel image.
        if target in needed and s[idx]<=max(720,s[target]): cover[idx].add(target)
    covered_by_any=set().union(*cover)
    unmatched=needed-covered_by_any
    for i in unmatched:
        cover[i].add(i)
    todo=needed.copy()
    heap=[(-len(item),s[i],i) for i,item in enumerate(cover) if item]
    heapq.heapify(heap)
    chosen=[]
    while todo:
        old,side,i=heapq.heappop(heap)
        hits=cover[i]&todo
        if not hits: continue
        if -old!=len(hits):
            heapq.heappush(heap,(-len(hits),side,i))
            continue
        chosen.append(i)
        todo.difference_update(hits)
    df=scenes.iloc[chosen].reset_index()
    return df.to_dict("records"),len(unmatched),len(needed)


def choose(years):
    rows=read("plots.json.gz")["rows"]
    ids=sorted(r[0] for r in rows)
    crops={}
    import gzip
    for shard in (WARD/"records").glob("*.json.gz"):
        with gzip.open(shard,"rt",encoding="utf8") as f:
            for plot,p in json.load(f).items():
                crops[plot]=[p["crops"][row["crop"]][:4] for row in p["years"]]
    CACHE.mkdir(exist_ok=True, parents=True)
    native=native_plan(years)
    for year in years:
        result,partial,needed=select_year(year,ids,crops,native[year])
        # Private archive pointers stay with the research build inputs.
        (CACHE/f"selected-{year}.json").write_text(json.dumps(result,separators=(",",":")))
        (CACHE/f"native-{year}.json").write_text(json.dumps(sorted(native[year])))
        print(f"{year}: {len(native[year])} original tiles plus {len(result)} wide images for {needed}/{len(ids)} inspection frames on grid edges ({partial} large frames).",flush=True)


def acquire(year, rows, workers):
    from cmap_training_release import GCSZip
    from context_local_cloud import LocalCloud
    target=CACHE/"source"/str(year)
    target.mkdir(parents=True,exist_ok=True)
    grouped=defaultdict(list)
    for row in rows:
        dest=target/(row["plot_id"]+".jpg")
        if dest.exists() and hashlib.sha256(dest.read_bytes()).hexdigest()==row["wide_image_sha256"]:
            continue
        grouped[row["wide_bucket"],row["wide_archive_object"],row["wide_generation"]].append(row)
    # LocalCloud has a locked authorization cache; one client per bucket avoids refreshing per archive.
    clients={key[0]:LocalCloud(key[0]) for key in grouped}
    def fetch(pair):
        (bucket,obj,generation),batch=pair
        with GCSZip(clients[bucket],obj,generation) as source, zipfile.ZipFile(source) as archive:
            for row in batch:
                content=archive.read(row["wide_member"])
                if hashlib.sha256(content).hexdigest()!=row["wide_image_sha256"]:
                    raise ValueError("Archived wide image differs from released input digest.")
                dest=target/(row["plot_id"]+".jpg")
                temp=dest.with_suffix(".tmp")
                temp.write_bytes(content)
                temp.replace(dest)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for _ in pool.map(fetch,grouped.items()): pass


def stamp(canvas, raw, x, y, side, west, north):
    pixels = raw.width
    xs,ys=TO_MERC.transform([x,x+side,x,x+side],[y+side,y+side,y,y])
    world=np.column_stack(((np.asarray(xs)-west)/STEP,(north-np.asarray(ys))/STEP))
    left,top=np.floor(world.min(axis=0)).astype(int)
    right,bottom=np.ceil(world.max(axis=0)).astype(int)
    design=np.column_stack((world-[left,top],np.ones(4)))
    src=np.array([[0,0],[pixels,0],[0,pixels],[pixels,pixels]])
    coeff=np.linalg.lstsq(design,src,rcond=None)[0]
    if np.max(np.abs(design@coeff-src))>.065: raise ValueError("Source projection error exceeds tolerance.")
    patch=raw.convert("RGBA").transform((right-left,bottom-top),Image.Transform.AFFINE,
            tuple(coeff.T.ravel()),resample=Image.Resampling.BILINEAR,fillcolor=(0,0,0,0))
    canvas.paste(patch,(left,top),patch)
    patch.close()


def pending_tiles(year):
    planned=json.loads((CACHE/f"native-{year}.json").read_bytes())
    thumb=CACHE.parent/"source-thumbnails"/str(year)
    return [key for key in planned if not (TILES/str(year)/(key+".jpg")).is_file() and
            not ((thumb/(key+".png")).is_file() and (thumb/(key+".json")).is_file())]


def display_mask(ward, bounds, size):
    """Keep the current ward and every square needed by a parcel inspector."""
    west, _, _, north = bounds
    mask = Image.new("L", size)
    draw = ImageDraw.Draw(mask)
    projection = Transformer.from_crs(4326, 3857, always_xy=True)
    ward = shapely.transform(ward, projection.transform, interleaved=False).buffer(3 * STEP)
    def ring(coords):
        return [((x-west)/STEP, (north-y)/STEP) for x,y in coords]
    for polygon in shapely.get_parts(ward):
        draw.polygon(ring(polygon.exterior.coords), fill=255)
        for hole in polygon.interiors:
            draw.polygon(ring(hole.coords), fill=0)
    import gzip
    for shard in (WARD / "records").glob("*.json.gz"):
        with gzip.open(shard, "rt", encoding="utf8") as stream:
            for plot in json.load(stream).values():
                for crop in plot["crops"]:
                    if crop is None: continue
                    w,s,e,n = crop[:4]
                    draw.rectangle((math.floor((w-west)/STEP)-2, math.floor((north-n)/STEP)-2,
                                    math.ceil((e-west)/STEP)+2, math.ceil((north-s)/STEP)+2), fill=255)
    return mask


def render(year, rows, publish_index=True):
    ward,bounds,h=shape_and_frame()
    west,south,east,north=bounds
    width=math.ceil((east-west)/STEP); height=math.ceil((north-south)/STEP)
    canvas=Image.new("RGBA",(width,height))
    receipts=[]
    for r in sorted(rows,key=lambda r:-r["wide_side"]):
        path=CACHE/"source"/str(year)/(r["plot_id"]+".jpg")
        data=path.read_bytes()
        receipt=hashlib.sha256(data).hexdigest()
        if receipt!=r["wide_image_sha256"]:raise ValueError("Mosaic source image checksum changed.")
        receipts.append(receipt)
        with Image.open(io.BytesIO(data)) as raw:
            if raw.size!=(384,384) or raw.mode!="RGB":raise ValueError("Unexpected wide image dimensions.")
            stamp(canvas,raw,r["wide_left"],r["wide_bottom"],r["wide_side"],west,north)
    # Only the supplemental context images go in the shared overview overlay.
    reduced=canvas.resize((WIDTH,h),Image.Resampling.LANCZOS)
    reduced.save(CACHE/f"{year}.png",compress_level=3);reduced.close()
    ctx_info=dict(bounds=list(bounds),sourceSha256=hashlib.sha256("".join(sorted(receipts)).encode()).hexdigest(),
                  sourceTileCount=len(receipts))
    (CACHE/f"{year}.json").write_text(json.dumps(ctx_info,separators=(",",":")))
    thumb=CACHE.parent/"source-thumbnails"/str(year)
    native=json.loads((CACHE/f"native-{year}.json").read_bytes())
    for key in native:
        x,y=map(int,key.split("_"))
        small=thumb/(key+".png")
        if (TILES/str(year)/(key+".jpg")).is_file():
            source={}
            with native_tile(year,(x,y),source) as raw:
                with raw.resize((512,512),Image.Resampling.LANCZOS) as im:
                    stamp(canvas,im,x*1024,y*1024,1024,west,north)
            receipts.extend(source.values())
        else:
            receipt=json.loads(small.with_suffix(".json").read_bytes())
            data=small.read_bytes()
            if hashlib.sha256(data).hexdigest()!=receipt["derivativeSha256"]:
                raise ValueError("Native detail derivative digest differs from restored source receipt.")
            receipts.append(receipt["sha256"])
            with Image.open(io.BytesIO(data)) as raw:
                if raw.size!=(512,512): raise ValueError("Native derivative too small for detail export.")
                stamp(canvas,raw,x*1024,y*1024,1024,west,north)
    dest=DETAIL/str(year)
    dest.mkdir(exist_ok=True,parents=True)
    mask=display_mask(ward,bounds,(width,height))
    previous=CACHE/f"detail-{year}.json"
    prior=json.loads(previous.read_bytes()) if previous.exists() else {}
    occupied=[]; file_bytes=0; hashes={}
    for row in range(math.ceil(height/TILE)):
        for col in range(math.ceil(width/TILE)):
            extent=(col*TILE,row*TILE,(col+1)*TILE,(row+1)*TILE)
            clip=mask.crop(extent)
            if not clip.getbbox():
                clip.close()
                continue
            patch=canvas.crop(extent)
            if clip.getextrema()[0] < 255:
                alpha=ImageChops.multiply(patch.getchannel("A"),clip)
                patch.putalpha(alpha)
                alpha.close()
            clip.close()
            if patch.getbbox():
                name=f"{col}_{row}"
                file=dest/(name+".webp")
                patch.save(file,quality=73,method=4)
                occupied.append(name);file_bytes+=file.stat().st_size
                hashes[name]=hashlib.sha256(file.read_bytes()).hexdigest()
            patch.close()
    mask.close()
    # Retire only outputs named in this year's preceding generated receipt.
    for key in set(prior.get("tiles",[])) - set(occupied):
        if not all(part.isdigit() for part in key.split("_")): raise ValueError("Invalid previous tile index")
        (dest/(key+".webp")).unlink(missing_ok=True)
    if {f.stem for f in dest.glob("*.webp")}!=set(occupied):raise ValueError("Unexpected detail tiles.")
    canvas.close()
    info=dict(bounds=list(bounds),sourceSha256=hashlib.sha256("".join(sorted(receipts)).encode()).hexdigest(),
              sourceTileCount=len(receipts),contextImageCount=len(rows),nativeTileCount=len(native),
              year=year,imageBytes=file_bytes,tiles=occupied,sha256=hashes)
    (CACHE/f"detail-{year}.json").write_text(json.dumps(info,separators=(",",":")))
    if publish_index: update_manifest(bounds)
    print(f"{year}: {len(occupied)} detail tiles, {file_bytes:,} bytes; map overlay ready.",flush=True)


def update_manifest(bounds):
    # Local startup may select any year; no private archive metadata belongs in the public manifest.
    available={}
    for path in sorted(CACHE.glob("detail-[0-9][0-9][0-9][0-9].json")):
        metadata=json.loads(path.read_bytes())
        available[str(metadata["year"])]={k:metadata[k] for k in
                ("sourceSha256","sourceTileCount","nativeTileCount","contextImageCount","tiles","imageBytes","sha256")}
    manifest=dict(bounds3857=list(bounds),step=STEP,tileSize=TILE,years=available,
                  urlTemplate="ward27/detail/{year}/{key}.webp",
                  source="Cook County GIS annual orthophotography from verified original tiles and study context photographs")
    tmp=DETAIL/"index.tmp";tmp.write_text(json.dumps(manifest,separators=(",",":")));tmp.replace(DETAIL/"index.json")
    quick={**manifest,"years":{year:values["tiles"] for year,values in available.items()}}
    tmp=DETAIL/"coverage.tmp";tmp.write_text(json.dumps(quick,separators=(",",":")));tmp.replace(DETAIL/"coverage.json")


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--select",action="store_true")
    ap.add_argument("--build",action="store_true")
    ap.add_argument("--manifest",action="store_true",help="Rebuild public indexes from the verified tile receipts.")
    ap.add_argument("--years",type=int,nargs="*",default=list(range(2025,2009,-1)))
    ap.add_argument("--workers",type=int,default=8)
    ap.add_argument("--render-workers",type=int,choices=(1,2,3),default=1)
    ap.add_argument("--wait-native",action="store_true",help="Build available years as archive thumbnails arrive.")
    args=ap.parse_args()
    if args.select:choose(args.years)
    if args.manifest:update_manifest(shape_and_frame()[1])
    if args.build:
        configure_archive_reader()
        pending=args.years.copy()
        for y in pending:
            selected=json.loads((CACHE/f"selected-{y}.json").read_bytes())
            acquire(y,selected,args.workers)
        while pending:
            ready=[y for y in pending if not pending_tiles(y)]
            if not ready and not args.wait_native:
                raise ValueError(f"Missing restored original tiles: { {y:len(pending_tiles(y)) for y in pending} }")
            if ready:
                def render_one(y):
                    render(y,json.loads((CACHE/f"selected-{y}.json").read_bytes()),publish_index=False)
                with ThreadPoolExecutor(max_workers=args.render_workers) as pool:
                    list(pool.map(render_one,ready))
                update_manifest(shape_and_frame()[1])
                pending=[y for y in pending if y not in ready]
            if pending and not ready:
                time.sleep(5)
