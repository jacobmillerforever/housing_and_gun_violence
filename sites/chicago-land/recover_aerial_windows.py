"""Checkpoint annual map windows in private storage and pack only verified windows."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import os
from pathlib import Path
import subprocess
import sys
import time
import zipfile

from google.api_core.exceptions import PreconditionFailed
from google.cloud import storage

import build_city_aerials as aerial


YEAR, STEP = 2023, 4
BUCKET = "chicagolotbylot-atlas-prod"
PREFIX = "build-scratch/imagery-2023-v1/"
SCRATCH = aerial.WORK / "windows" / str(YEAR)


def original_catalog():
    path = Path(__file__).with_name("2023-original-catalog.json")
    dest = aerial.WORK / "catalog" / "naip-2023.json"
    dest.parent.mkdir(parents=True,exist_ok=True)
    dest.write_bytes(path.read_bytes())


def files(x,y):
    tiles = aerial.grid(aerial.MAX_Z)
    images = [aerial.area_tile(YEAR,aerial.MAX_Z,i,j) for i in range(x,x+STEP)
              for j in range(y,y+STEP) if (i,j) in tiles]
    return [*images, SCRATCH/"receipts"/f"{x}-{y}.json"]


def checkpoint(bucket, pos):
    x,y = pos
    blob = bucket.blob(f"{PREFIX}{x}-{y}.zip")
    if blob.exists():
        return
    try:
        aerial.render_chunk(YEAR,x,y,STEP)
    except Exception:
        # Restart Rasterio on retries to discard cached short reads from the source TIFF.
        for attempt in range(4):
            time.sleep(2**attempt)
            result = subprocess.run([sys.executable,__file__,str(x),str(y)],check=False)
            if result.returncode == 0:
                break
        else:
            raise RuntimeError(f"Source window {x}/{y} is still unreadable")
    out = io.BytesIO()
    with zipfile.ZipFile(out,"w",compression=zipfile.ZIP_STORED) as archive:
        for path in files(x,y):
            archive.writestr(path.relative_to(SCRATCH).as_posix(),path.read_bytes())
    content = out.getvalue()
    blob.metadata = {"sha256":hashlib.sha256(content).hexdigest()}
    try:
        blob.upload_from_string(content,content_type="application/zip",if_generation_match=0,checksum="auto")
    except PreconditionFailed:
        blob.reload()
        if blob.metadata.get("sha256") != hashlib.sha256(content).hexdigest():
            raise
    print(f"Saved window {x}/{y} ({len(content)} bytes)",flush=True)


def hydrate(bucket,pos):
    x,y=pos
    blob=bucket.get_blob(f"{PREFIX}{x}-{y}.zip")
    if blob is None:
        raise FileNotFoundError(f"Missing verified source window {x}/{y}")
    content=blob.download_as_bytes(if_generation_match=blob.generation,checksum="auto")
    if hashlib.sha256(content).hexdigest()!=blob.metadata["sha256"]:
        raise ValueError("Window checkpoint changed")
    expected=files(x,y)
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        if set(archive.namelist())!={p.relative_to(SCRATCH).as_posix() for p in expected}:
            raise ValueError("Window checkpoint does not match its municipal tile grid")
        for p in expected:
            p.parent.mkdir(parents=True,exist_ok=True)
            p.write_bytes(archive.read(p.relative_to(SCRATCH).as_posix()))


def main():
    original_catalog()
    aerial.raster_modules()
    if len(sys.argv)==3:
        aerial.render_chunk(YEAR,int(sys.argv[1]),int(sys.argv[2]),STEP)
        return
    bucket=storage.Client().bucket(BUCKET)
    chunks=sorted({(x//STEP*STEP,y//STEP*STEP) for x,y in aerial.grid(aerial.MAX_Z)})
    if os.environ["CITY_REPAIR"]=="render":
        i,n=int(os.environ["CLOUD_RUN_TASK_INDEX"]),int(os.environ["CLOUD_RUN_TASK_COUNT"])
        batch=chunks[i::n]
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda pos:checkpoint(bucket,pos),batch))
        print(f"Verified all {len(batch)} windows assigned to batch {i}",flush=True)
    else:
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda pos:hydrate(bucket,pos),chunks))
        aerial.assemble(YEAR,4,STEP,True)


if __name__=="__main__":
    main()
