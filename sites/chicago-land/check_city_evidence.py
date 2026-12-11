"""Verify privately deployed parcel histories and exact JPEGs against dated local inputs."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import struct
import subprocess
from statistics import median
import time
from urllib.parse import urlparse
from urllib.parse import quote

from PIL import Image
import pyarrow.parquet as pq
import requests
import duckdb

from build_evidence import HERE, ROOT, TRAINING, YEARS
from stage_city_evidence import BUCKET, CLI, PROJECT, ENV, OUTPUT, PREFIX, auth


def check_pack_headers():
    receipts=[row for path in (OUTPUT/"receipts").glob("*.json") for row in json.loads(path.read_bytes()) if row["key"].endswith(".pack")]
    assert len(receipts)==368 and len({row["key"] for row in receipts})==368
    def check(row):
        url=f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/{quote(PREFIX+row['key'],safe='')}"
        response=requests.get(url,headers={**auth(),"Range":"bytes=0-1027","Accept-Encoding":"identity"},
                              params={"alt":"media","generation":row["generation"]},timeout=45)
        response.raise_for_status()
        assert response.status_code==206 and response.headers["Content-Range"]==f"bytes 0-1027/{row['size']}"
        offsets=struct.unpack("<257I",response.content)
        assert offsets[0]==1028 and offsets[-1]==row["size"] and tuple(sorted(offsets))==offsets
        spans=[b-a for a,b in zip(offsets,offsets[1:])]
        if row["key"].startswith("private/") or row["key"].split("/")[2] in ("base","features"):
            assert min(spans)>0
        return max(spans)
    with ThreadPoolExecutor(max_workers=12) as pool:
        largest=max(pool.map(check,receipts))
    assert largest<=4_000_000
    print(f"Verified all 94,208 parcel lookup ranges; largest compressed subgroup {largest:,} bytes.",flush=True)


def cli(*args):
    return subprocess.run([str(CLI),*args,"--quiet"],env=ENV,capture_output=True,check=True,text=True).stdout.strip()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--years",nargs="+",type=int,choices=list(YEARS),default=list(YEARS))
    parser.add_argument("--pack-headers-only",action="store_true")
    parser.add_argument("--tile-year",type=int,choices=list(YEARS))
    args=parser.parse_args()
    if args.pack_headers_only:
        check_pack_headers()
        return
    base=cli("run","services","describe","lotbylot-evidence","--project",PROJECT,"--region","us-central1","--format=value(status.url)")
    host=urlparse(base)
    assert host.scheme=="https" and host.hostname.startswith("lotbylot-evidence-") and host.hostname.endswith(".run.app")
    headers={"Authorization":"Bearer "+cli("auth","print-identity-token")}
    assert requests.get(base+"/health",timeout=30).status_code in (401,403)
    session=requests.Session()
    session.headers.update(headers)
    health=session.get(base+"/health",timeout=85)
    health.raise_for_status()
    assert health.text=="ok"
    print("Verified IAM-private gateway",flush=True)
    if args.tile_year:
        folder=f"{base}/citywide/aerial/{args.tile_year}/"
        result=session.get(folder+"index.json",timeout=40)
        result.raise_for_status()
        index=result.json()
        levels=sorted(int(k) for k in index if k.isdigit())
        for z in (levels[0],levels[-1]):
            rows=index[str(z)]
            y,row=next(iter(rows.items()))
            x,offset,count=row[:3]
            direct=folder+f"{z}/{x}/{y}.webp"
            response=session.get(direct,timeout=40)
            assert response.status_code==200 and response.headers["Content-Type"]=="image/webp"
            assert "private" in response.headers["Cache-Control"] and "Content-Range" not in response.headers
            assert response.headers["Content-Length"]==str(count)
            partial=session.get(folder+"tiles.bin",headers={"Range":f"bytes={offset}-{offset+count-1}"},timeout=40)
            assert partial.status_code==206 and response.content==partial.content
            with Image.open(io.BytesIO(response.content)) as im:
                print(f"Checked {args.tile_year} z{z}: {im.size}, {count:,} identical bytes.",flush=True)
            assert session.head(direct,timeout=30).headers["Content-Length"]==str(count)
            assert session.get(direct,headers={"If-None-Match":response.headers["ETag"]},timeout=30).status_code==304
        assert session.get(folder+f"{levels[0]}/0/0.webp",timeout=30).status_code==404
        return
    sample=next((HERE/"dist/pilot/records").glob("plot_*.json"))
    pilot=json.loads(sample.read_bytes())
    plot=pilot["id"]
    address=base+"/v1/plots/"+plot
    started=time.perf_counter()
    history=session.get(address+".json",timeout=85)
    history.raise_for_status()
    d=history.json()
    assert d["base"][0]==pilot["history"] and d["base"][2]==pilot["pins"]
    for f,r in zip(d["features"],pilot["years"],strict=True):
        assert abs((f[1] or 0)-(r["buildingArea"] or 0))<=1 and abs((f[2] or 0)-(r["assessedBuildingValue"] or 0))<=1
    print(f"Verified sixteen years of pilot evidence through the service ({time.perf_counter()-started:.2f}s, {len(history.content)} bytes)",flush=True)
    # This study-catalogue plot has actual archive images, but neither atlas cohort included it.
    excluded="plot_002976fa75cbb341a104"
    dbase=duckdb.connect()
    fixed=f"read_parquet('{(ROOT/'output/site-state-v12/parcel_histories_2010_2025.parquet').as_posix()}')"
    inventory=f"read_parquet('{(ROOT/'output/vacancy-2025-five-inventories/plots_2025.parquet').as_posix()}')"
    assert dbase.execute(f"select count(*) from (select plot_id from {fixed} union all select plot_id from {inventory}) where plot_id=?",[excluded]).fetchone()==(0,)
    for hidden in ["/private/model-index/2025/archives.json",f"/v1/plots/{excluded}.json",f"/v1/plots/{excluded}/2010/close.jpg"]:
        assert session.get(base+hidden,timeout=85).status_code==404
    extra="plot_000873f10079e7339f94"
    sup=session.get(base+"/v1/plots/"+extra+".json",timeout=85)
    sup.raise_for_status()
    row=sup.json()
    assert not row["base"][1] and row["base"][0][-1]=="Y" and [2010,2025,"dated_reference_footprint_fallback"] in row["geometry"]
    converted="plot_0153349ada9dbab49471"
    case=session.get(base+"/v1/plots/"+converted+".json",timeout=85)
    case.raise_for_status()
    assert case.json()["base"][:2]==list(dbase.execute(f"select replacement_history,true from {fixed} where plot_id=?",[converted]).fetchone())
    raw=session.get(base+"/citywide/evidence/features/0.pack",headers={"Range":"bytes=0-7"},timeout=45)
    assert raw.status_code==206 and raw.headers["Content-Range"].startswith("bytes 0-7/") and len(raw.content)==8
    assert session.get(base+"/citywide/evidence/features/0.pack",headers={"If-None-Match":raw.headers["ETag"]},timeout=45).status_code==304
    tasks=[]
    for year in args.years:
        record=pq.read_table(TRAINING/f"images/committed_{year}.parquet",filters=[("plot_id","=",plot)],
                             columns=["close_image_sha256","wide_image_sha256"]).to_pylist()[0]
        tasks += [(year,kind,record.get(kind+"_image_sha256")) for kind in ("close","wide","outline")]
    def verify(task):
        year,kind,digest=task
        route=f"/{year}/{kind}."+("png" if kind=="outline" else "jpg")
        started=time.perf_counter()
        for attempt in range(3):
            res=requests.get(address+route,headers=headers,timeout=85)
            if res.status_code in (429,502,503,504) and attempt<2:
                time.sleep(1+attempt)
                continue
            res.raise_for_status()
            break
        assert not digest or hashlib.sha256(res.content).hexdigest()==digest
        with Image.open(io.BytesIO(res.content)) as image:
            assert image.size==(384,384)
            if kind=="outline":
                assert image.mode=="RGBA" and image.getchannel("A").getextrema()==(0,255)
        return year,kind,len(res.content),time.perf_counter()-started
    with ThreadPoolExecutor(max_workers=3) as pool:
        images=list(pool.map(verify,tasks))
    jpeg=[row for row in images if row[1]!="outline"]
    print(f"Compared {len(jpeg)} original JPEG checksums; verified {len(args.years)} matching mask outlines. "
          f"Median JPEG {median(r[2] for r in jpeg):,.0f} bytes in {median(r[3] for r in jpeg):.2f}s.",flush=True)


if __name__=="__main__":
    main()
