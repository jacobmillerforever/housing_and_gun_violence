"""Restore only the Ward 27 source tile windows, caching small RGB derivatives."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import argparse
import base64
import hashlib
import io
import math
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
import zipfile

import numpy as np
import pyarrow.parquet as pq
import shapely
from PIL import Image
from shapely.geometry import box

from build_ward_aerials import CACHE, COUNTY_CACHE, NATIVE, ROOT, TILES, checksum, read, save, shape_and_frame
from context_cloud_common import RemoteZip, grouped_zip_members, request


def cache_image(year, key, content, provenance):
    if checksum(content) != provenance["sha256"]:
        raise ValueError(f"Source digest disagreement in {year}/{key}")
    path = COUNTY_CACHE / str(year) / Path(key).with_suffix(".png")
    path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(io.BytesIO(content)) as im:
        if im.size != (2048,2048) or im.format != "JPEG":
            raise ValueError(f"Unexpected native tile in {year}/{key}")
        im.draft("RGB", (1024,1024))
        small = im.convert("RGB").resize((512,512),Image.Resampling.LANCZOS)
        if np.asarray(small).std() < 2:
            raise ValueError(f"Empty original tile in {year}/{key}")
        with NamedTemporaryFile(dir=path.parent,delete=False) as staged:
            small.save(staged,format="PNG",compress_level=1)
    Path(staged.name).replace(path)
    save(path.with_suffix(".json"), {**provenance,"derivativeSha256":checksum(path.read_bytes())})


def ward_keys():
    geom = shapely.transform(shape_and_frame()[0], NATIVE.transform, interleaved=False)
    w,s,e,n = (math.floor(v/1024) for v in geom.bounds)
    return [f"{x}_{y}.jpg" for x in range(w,e+1) for y in range(s,n+1)
            if geom.intersects(box(x*1024,y*1024,(x+1)*1024,(y+1)*1024))]


def discover_native_tiles(cloud, keys, version, years):
    wanted=set(keys)
    def listing(year):
        params={"prefix":f"{version}/source_tiles/{year}/","maxResults":1000,
                "fields":"nextPageToken,items(name,generation,size)"}
        rows={}
        while True:
            response=request(cloud.session,"GET",f"https://storage.googleapis.com/storage/v1/b/{cloud.bucket}/o",
                             params=params)
            response.raise_for_status()
            page=response.json()
            for entry in page.get("items",[]):
                name=entry["name"].rsplit("/",1)[-1]
                if name in wanted:
                    rows[name]=entry
            if not page.get("nextPageToken"):
                return str(year),rows
            params["pageToken"]=page["nextPageToken"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(pool.map(listing,years))


def restore(year, keys, drive_rows, objects, authorized, cloud, workers, only,
            cache_dir=COUNTY_CACHE, extension=".png", store=cache_image):
    drive_groups = defaultdict(list)
    gcs = []
    missing = []
    for key in keys:
        local = cache_dir / str(year) / Path(key).with_suffix(extension)
        if (TILES / str(year) / key).is_file():
            continue
        if local.exists() and local.with_suffix(".json").exists():
            receipt=read(local.with_suffix(".json"))
            if receipt["derivativeSha256"]==checksum(local.read_bytes()):
                continue
        obj = objects.get(str(year),{}).get(key)
        ref = drive_rows.get(f"{year}/{key}")
        if obj:
            gcs.append((key,obj))
        elif ref:
            drive_groups[ref["drive_id"]].append(ref)
        else:
            missing.append(key)

    def download_archive(rows):
        from google.auth.transport.requests import AuthorizedSession
        first = rows[0]
        with AuthorizedSession(authorized.credentials) as session, RemoteZip(
                session,first["drive_id"],first["archive_bytes"]) as stream:
            stream.seek(max(0,stream.size-256*1024))
            stream.read()
            by_member={r["member"]:r for r in rows}
            with zipfile.ZipFile(stream) as archive:
                for member,payload in grouped_zip_members(archive,stream,by_member,maximum_span=8*1024*1024):
                    row=by_member[member]
                    path=row["key"].split("/")[1]
                    store(year,path,payload,{"source":"study Drive native tile archive",
                                "sha256":row["sha256"],"member":member})

    def download_object(task):
        from urllib.parse import quote
        key, meta = task
        url = f"https://storage.googleapis.com/storage/v1/b/{cloud.bucket}/o/{quote(meta['name'],safe='')}"
        response = cloud.session.request("GET",url,params={"generation":meta["generation"],"alt":"media"},
                                         timeout=(12,80))
        response.raise_for_status()
        content = response.content
        md5 = base64.b64encode(hashlib.md5(content).digest()).decode()
        if (len(content) != int(meta["size"]) or "md5="+md5 not in response.headers.get("X-Goog-Hash","") or
                str(response.headers.get("X-Goog-Generation")) != str(meta["generation"])):
            raise ValueError(f"Cloud archive receipt mismatch: {year}/{key}")
        store(year,key,content,{"source":"study GCS native tile archive","sha256":checksum(content),
                                      "generation":meta["generation"]})

    print(year,"restoring",sum(map(len,drive_groups.values())),"Drive and",len(gcs),
          "GCS native tiles;",len(missing),"unavailable",flush=True)
    # Split spatially large ZIP groups so a single large batch cannot stall a vintage.
    batches = [rows[i:i+14] for rows in drive_groups.values() for i in range(0,len(rows),14)]
    if only == "gcs":
        batches = []
    if only == "drive":
        gcs = []
    with ThreadPoolExecutor(workers) as pool:
        futures = [pool.submit(download_archive,rows) for rows in batches]
        futures += [pool.submit(download_object,obj) for obj in gcs]
        for future in futures:
            future.result()
    print(year,"original source restore complete",flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--years",type=int,nargs="+",default=[2025,2013,2016,2018,2020,2022,2024,2010,
                                                             2011,2012,2014,2015,2017,2019,2021,2023])
    parser.add_argument("--cloud-index",type=Path,default=ROOT/"tmp/ward27-cloud-tiles.json")
    parser.add_argument("--refresh-cloud-index",action="store_true",
                        help="Refresh the generation-pinned GCS index for the requested years")
    parser.add_argument("--workers",type=int,default=8)
    parser.add_argument("--only",choices=["drive","gcs","both"],default="both")
    args=parser.parse_args()
    sys.path.append(str(ROOT/"model"))
    from imagery import drive_session
    from context_local_cloud import LocalCloud
    import chicago_infill
    legacy=ROOT/"archive/legacy-workspace"
    sys.path.append(str(legacy/"scripts"))
    chicago_infill.__path__.append(str(legacy/"src/chicago_infill"))
    directory=ROOT/"data/interim/research/cmap_training_sample_v1"
    config=read(directory/"cloud_job/data/config.json")
    bucket=config["output_bucket"]
    index={row["key"]:row for row in pq.read_table(directory/"images/source_tiles.parquet").to_pylist()}
    keys=ward_keys()
    objects=read(args.cloud_index) if args.cloud_index.exists() else {}
    discover=[y for y in args.years if args.refresh_cloud_index or str(y) not in objects]
    cloud=LocalCloud(bucket) if args.only!="drive" or discover else None
    if discover:
        objects.update(discover_native_tiles(cloud,keys,config["version"],discover))
        save(args.cloud_index,objects)
    with (drive_session("windows") if args.only != "gcs" else nullcontext()) as auth:
        for year in args.years:
            restore(year,keys,index,objects,auth,cloud,args.workers,args.only)


if __name__ == "__main__":
    main()
