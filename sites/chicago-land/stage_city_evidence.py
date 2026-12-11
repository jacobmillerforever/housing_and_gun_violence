"""Stage completed evidence packs privately, with resumable per-object integrity receipts."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from urllib.parse import quote

import requests

from build_city_evidence import OUTPUT
from build_evidence import YEARS
from provision_citywide import cloud_cli

BUCKET="chicagolotbylot-atlas-prod"
PREFIX="releases/citywide-2010-2025-v1/"
PROJECT="chicagolotbylot"
CLI, ENV = cloud_cli()
auth_lock=threading.Lock()
saved_token=None
expires=0


def auth():
    global saved_token,expires
    with auth_lock:
        if time.monotonic()>=expires:
            saved_token=subprocess.run([str(CLI),"auth","print-access-token","--quiet"],env=ENV,check=True,
                                       text=True,capture_output=True).stdout.strip()
            expires=time.monotonic()+2700
        return {"Authorization":"Bearer "+saved_token}


def upload(path):
    key=path.relative_to(OUTPUT).as_posix()
    if path.suffix not in (".pack",".json") or not key.startswith(("private/model-index/","citywide/evidence/")):
        raise ValueError("Unexpected release input")
    data=path.read_bytes()
    digest=base64.b64encode(hashlib.md5(data).digest()).decode()
    obj=PREFIX+key
    meta=f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/{quote(obj,safe='')}"
    for attempt in range(8):
        try:
            result=requests.get(meta,headers=auth(),params={"fields":"name,size,md5Hash,generation"},timeout=45)
            if result.status_code==404:
                result=requests.post(f"https://storage.googleapis.com/upload/storage/v1/b/{BUCKET}/o",
                    headers={**auth(),"Content-Type":"application/octet-stream"},params={"uploadType":"media",
                    "name":obj,"ifGenerationMatch":"0","fields":"name,size,md5Hash,generation"},data=data,timeout=(20,150))
            if result.status_code in (408,412,429,500,502,503,504):
                raise requests.ConnectionError("Transient staging response")
            result.raise_for_status()
            receipt=result.json()
            if receipt["md5Hash"]!=digest or int(receipt["size"])!=len(data) or receipt["name"]!=obj:
                raise ValueError("Remote immutable pack differs: "+key)
            return dict(key=key,size=len(data),sha256=hashlib.sha256(data).hexdigest(),generation=receipt["generation"])
        except (requests.ConnectionError,requests.Timeout):
            if attempt==7:
                raise
            time.sleep(min(2**attempt,20))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase",choices=["base","geometry","classes","features","permits","map-permits","cmap","model","remaining-model-years","public-evidence","evict-verified-scratch","finalize"])
    p.add_argument("--year",type=int,choices=list(YEARS))
    p.add_argument("--discard-generated",action="store_true",help="Discard only this stage's freshly verified temporary outputs.")
    args=p.parse_args()
    if args.phase=="finalize":
        files={}
        total_index_bytes=0
        complete_years=[]
        confirmed={}
        for s in ["base","geometry","classes","features","permits","map-permits","cmap",*map(str,YEARS)]:
            rows=json.loads((OUTPUT/"receipts"/(s+".json")).read_bytes())
            count=17 if s=="base" or s.isdigit() else 16
            if len(rows)!=count or len({r["key"] for r in rows})!=count:
                raise ValueError("Missing stage receipt: "+s)
            for row in rows:
                assert int(row["generation"])>0 and row["size"]>0 and len(row["sha256"])==64
                confirmed[PREFIX+row["key"]]=(row["generation"],row["size"])
                if s.isdigit():
                    total_index_bytes+=row["size"]
                else:
                    files[row["key"]]={"bytes":row["size"],"sha256":row["sha256"]}
            if s.isdigit():
                complete_years.append(int(s))
        for directory in ["citywide/evidence/","private/model-index/"]:
            params={"prefix":PREFIX+directory,"maxResults":"1000","fields":"items(name,generation,size),nextPageToken"}
            while True:
                response=requests.get(f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o",headers=auth(),params=params,timeout=45)
                response.raise_for_status()
                listing=response.json()
                for item in listing.get("items",[]):
                    if item["name"] in confirmed:
                        expected=confirmed.pop(item["name"])
                        if (item["generation"],int(item["size"]))!=expected:
                            raise ValueError("A verified cloud asset has changed")
                if not listing.get("nextPageToken"):
                    break
                params["pageToken"]=listing["nextPageToken"]
        if confirmed:
            raise ValueError("Verified objects missing from immutable release")
        release={"schema":1,"years":complete_years,"plots":498820,"fixedPlots":488506,"plotYears":7981120,
                 "referenceFootprintYears":98729,"cmapVintages":[2010,2013,2015,2020,2023],"ownershipYear":2025,
                 "images":{"archivedViews":["wide","close"],"pairsIndexed":7981120,
                    "verification":"Each delivered JPEG is SHA-256 checked against the dated archive index.",
                    "outline":"Boundary derived from the checksum-verified wide image mask."},
                 "assets":files}
        path=OUTPUT/"citywide/evidence/release.json"
        path.write_text(json.dumps(release,separators=(",",":")),encoding="utf8")
        result=upload(path)
        (OUTPUT/"receipts/final-manifest.json").write_text(json.dumps([result]),encoding="utf8")
        print(f"Verified 16 model vintages and {len(files)} evidence objects. Total server-only index bytes: {total_index_bytes:,}. Manifest SHA-256: {result['sha256']}.")
        return
    if args.phase=="evict-verified-scratch":
        freed=0
        for receipt_file in (OUTPUT/"receipts").glob("*.json"):
            for receipt in json.loads(receipt_file.read_bytes()):
                path=(OUTPUT/receipt["key"]).resolve()
                if not path.is_relative_to(OUTPUT.resolve()) or path.suffix not in (".json",".pack"):
                    raise ValueError("Unexpected scratch path in staging receipt")
                if path.is_file():
                    if hashlib.sha256(path.read_bytes()).hexdigest()!=receipt["sha256"]:
                        raise ValueError("Local pack changed since successful upload")
                    path.unlink()
                    freed+=receipt["size"]
        print(f"Freed {freed:,} bytes of verified staging scratch.")
        return
    if args.phase=="public-evidence":
        for facet in ["base","features","geometry","cmap","permits","classes","map-permits"]:
            if not (OUTPUT/"receipts"/(facet+".json")).is_file():
                subprocess.run([sys.executable,str(Path(__file__).with_name("build_city_evidence.py")),facet],check=True)
                subprocess.run([sys.executable,__file__,facet],check=True)
        return
    if args.phase=="remaining-model-years":
        for year in YEARS:
            if (OUTPUT/"receipts"/f"{year}.json").is_file():
                continue
            subprocess.run([sys.executable,str(Path(__file__).with_name("build_city_evidence.py")),"model","--years",str(year)],check=True)
            subprocess.run([sys.executable,__file__,"model","--year",str(year),"--discard-generated"],check=True)
        return
    if args.phase=="model" and not args.year:
        p.error("pass --year for a model index")
    folder=OUTPUT/(f"private/model-index/{args.year}" if args.phase=="model" else f"citywide/evidence/{args.phase}")
    inputs=[folder/f"{d}.pack" for d in "0123456789abcdef"]
    if args.phase=="base":
        inputs += [folder.parent/"codebook.json"]
    if args.phase=="model":
        inputs += [folder/"archives.json"]
    receipt_path=OUTPUT/"receipts"/(str(args.year or args.phase)+".json")
    if receipt_path.is_file() and all(not f.is_file() for f in inputs):
        print(f"Stage receipt already on disk: {receipt_path.name}",flush=True)
        return
    if not all(p.is_file() for p in inputs):
        raise ValueError("Build the complete phase before staging")
    with ThreadPoolExecutor(max_workers=5) as pool:
        receipts=list(pool.map(upload,inputs))
    receipt_path.parent.mkdir(exist_ok=True)
    temp=receipt_path.with_suffix(".tmp")
    temp.write_text(json.dumps(receipts,indent=2),encoding="utf8")
    temp.replace(receipt_path)
    if args.discard_generated:
        for path,receipt in zip(inputs,receipts,strict=True):
            if hashlib.sha256(path.read_bytes()).hexdigest()!=receipt["sha256"]:
                raise ValueError("Local artifact changed during staging")
            path.unlink()
    print(f"Privately staged {len(receipts)} verified objects, {sum(r['size'] for r in receipts):,} bytes ({args.year or args.phase}).",flush=True)


if __name__=="__main__":
    main()
