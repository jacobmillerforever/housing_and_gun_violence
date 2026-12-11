"""Prepare and finalize one private Firebase Hosting version. Publishing is a separate operation.

Run stage_citywide.py first, then use --stage --sha256 with its printed digest.
"""
from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass
import gzip
import hashlib
import json
import os
from pathlib import Path
import random
import re
import subprocess
import threading
import time
from urllib.parse import urlsplit

import requests

from provision_citywide import cloud_cli


ROOT = Path(__file__).resolve().parents[2]
SITE = ROOT / "sites/chicago-land"
DIST = SITE / ".firebase-citywide/dist"
PROJECT = "chicagolotbylot"
RECEIPT = SITE / ".firebase-citywide/release.json"
API = "https://firebasehosting.googleapis.com/v1beta1"
VERSIONS = "sites/" + PROJECT + "/versions"
RETRY_STATUS = {408, 429, 500, 502, 503, 504}
HEX = re.compile(r"[0-9a-f]{64}")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def write_atomic(path, data):
    temp = path.with_suffix(".writing")
    temp.write_bytes(data)
    temp.replace(path)


@contextmanager
def single_runner():
    import msvcrt
    CACHE.mkdir(parents=True, exist_ok=True)
    with (CACHE / "run.lock").open("a+b") as stream:
        if not stream.tell():
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("Another staging process is active for this exact release.") from exc
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def serving_config():
    hosting = json.loads((SITE / "firebase.json").read_bytes())["hosting"]
    require(hosting["public"] == ".firebase-citywide/dist", "Unexpected Hosting public directory.")
    require(set(hosting) <= {"public", "predeploy", "headers", "rewrites"}, "Unmapped Hosting configuration field.")
    headers = []
    for rule in hosting["headers"]:
        require(set(rule) == {"source", "headers"}, "Unmapped cache rule.")
        fields = {h["key"]:h["value"] for h in rule["headers"]}
        require(len(fields) == len(rule["headers"]), "Duplicate headers within a rule.")
        headers.append({"glob":rule["source"], "headers":fields})
    rewrites = []
    for rule in hosting["rewrites"]:
        require(set(rule) == {"source", "run"} and
                rule["run"] == {"serviceId":"lotbylot-evidence", "region":"us-central1"},
                "Unexpected serving backend.")
        rewrites.append({"glob":rule["source"], "run":rule["run"]})
    return {"headers":headers, "rewrites":rewrites}


@dataclass
class Bundle:
    files: dict
    sizes: dict
    raw_sizes: dict
    config: dict
    identity: str
    source_paths: dict

    @property
    def labels(self):
        # GCP label values have a 63-character limit; preserve both digest halves.
        return {"atlas-stage-a":self.identity[:32], "atlas-stage-b":self.identity[32:]}

    def totals(self):
        return {"rawPerPath":EXPECTED_BYTES, "gzipPerPath":sum(self.sizes[h] for h in self.files.values()),
                "rawUnique":sum(self.raw_sizes.values()), "gzipUnique":sum(self.sizes.values())}


def prepare_bundle(stream):
    config = serving_config()
    require(DIST.is_dir() and DIST.resolve() == DIST and not DIST.is_junction(), "Unexpected staged directory or link.")
    paths = []
    for parent, dirs, names in os.walk(DIST):
        for name in dirs + names:
            p = Path(parent) / name
            require(not p.is_symlink() and not p.is_junction(), "A staged file or directory is a link.")
        paths.extend(Path(parent)/name for name in names)
    require(len(paths) == EXPECTED_COUNT, f"Expected {EXPECTED_COUNT} files; found {len(paths)}.")
    paths.sort(key=lambda p:p.relative_to(DIST).as_posix())
    blobs = CACHE / "blobs"
    if not stream:
        blobs.mkdir(exist_ok=True)
    cachefile = CACHE / "compression.json"
    prior = json.loads(cachefile.read_bytes()) if not stream and cachefile.exists() else {}
    compressed = {}
    overall = hashlib.sha256()
    total = 0
    files, sizes, raw_sizes, sources = {}, {}, {}, {}
    for p in paths:
        relative = p.relative_to(DIST).as_posix()
        raw = p.read_bytes()
        raw_hash = digest(raw)
        total += len(raw)
        overall.update(relative.encode("utf8") + b"\0" + bytes.fromhex(raw_hash))
        if raw_hash not in compressed:
            h = prior.get(raw_hash, "")
            saved = blobs/h if HEX.fullmatch(h) else None
            packed = saved.read_bytes() if saved and saved.is_file() else None
            if packed is None or digest(packed) != h or gzip.decompress(packed) != raw:
                packed = gzip.compress(raw, compresslevel=9, mtime=0)
                h = digest(packed)
                if not stream:
                    write_atomic(blobs/h, packed)
            compressed[raw_hash] = h
            sizes[h],raw_sizes[h] = len(packed), len(raw)
            if stream:
                sources[h] = p
        files["/" + relative] = compressed[raw_hash]
    require(overall.hexdigest() == FINGERPRINT and total == EXPECTED_BYTES,
            f"Staged content fails the reviewed allowlist fingerprint: {overall.hexdigest()}, {total} bytes.")
    if not stream:
        write_atomic(cachefile,canonical(compressed))
    identity=digest(canonical({"files":files,"config":config,"fingerprint":FINGERPRINT,"project":PROJECT}))
    return Bundle(files,sizes,raw_sizes,config,identity,sources)


class Firebase:
    def __init__(self):
        self.local = threading.local()
        self.lock = threading.Lock()
        self.access, self.expires = None, 0

    def token(self, rejected=None):
        with self.lock:
            if self.access is None or time.monotonic() >= self.expires or self.access == rejected:
                cli, env = cloud_cli()
                proc = subprocess.run([str(cli),"auth","print-access-token","--quiet","--project",PROJECT],
                                      env=env,capture_output=True,text=True,timeout=90)
                if proc.returncode or not proc.stdout.strip():
                    raise RuntimeError("The project-specific gcloud login could not provide an access token.")
                self.access, self.expires = proc.stdout.strip(), time.monotonic()+45*60
            return self.access

    def request(self, method, url, *, retry=True, optional=False, **kwargs):
        if not hasattr(self.local,"session"):
            self.local.session = requests.Session()
        for attempt in range(7):
            token = self.token()
            headers = {"Authorization":"Bearer "+token, "X-Goog-User-Project":PROJECT}
            if "data" in kwargs: headers["Content-Type"] = "application/octet-stream"
            delay = 0
            try:
                response = self.local.session.request(method,url,headers=headers,allow_redirects=False,
                                                      timeout=(15,90),**kwargs)
            except (requests.ConnectionError, requests.Timeout):
                if not retry or attempt == 6:
                    raise RuntimeError("Hosting connection failed; rerun the same command to resume.") from None
            else:
                with response:
                    if 200 <= response.status_code < 300:
                        if urlsplit(url).hostname == "upload-firebasehosting.googleapis.com": return {}
                        return response.json() if response.content else {}
                    if optional and response.status_code == 404: return None
                    if response.status_code == 401 and attempt == 0:
                        self.token(rejected=token)
                        continue
                    if not retry or response.status_code not in RETRY_STATUS or attempt == 6:
                        try: error = response.json().get("error",{})
                        except ValueError: error = {}
                        # Avoid printing response bodies, request headers, or OAuth artifacts.
                        raise RuntimeError(f"Hosting {method} {urlsplit(url).path} returned {response.status_code} "
                                           f"{error.get('status','')}. Rerun after correcting the reported status.")
                    digits = response.headers.get("Retry-After","")
                    if digits.isdigit(): delay=min(60,int(digits))
            time.sleep(max(delay,min(25,2**attempt)+random.random()))
        raise RuntimeError("Hosting request failed after retries.")

    def pages(self, resource, field, size):
        token, seen = None, set()
        while True:
            params={"pageSize":size}
            if token: params["pageToken"]=token
            response=self.request("GET",API+"/"+resource,params=params)
            yield from response.get(field,[])
            token=response.get("nextPageToken")
            if not token: return
            require(token not in seen, "Repeated pagination cursor.")
            seen.add(token)


def version_name(value):
    require(isinstance(value,str) and re.fullmatch(re.escape(VERSIONS)+r"/[A-Za-z0-9_-]+",value),
            "Unexpected Hosting version resource.")
    return value


def match(version,bundle):
    return all(version.get("labels",{}).get(k)==v for k,v in bundle.labels.items()) and version.get("config",{})==bundle.config


def ensure_unreleased(api,name):
    # Read-only release history covers both live and preview references.
    site="sites/"+PROJECT
    parents=[site]
    for channel in api.pages(site+"/channels","channels",100):
        path=channel["name"]
        require(re.fullmatch(re.escape(site)+r"/channels/[A-Za-z0-9_-]+",path),"Unexpected Hosting channel resource.")
        if not path.endswith("/live"): parents.append(path)
    for parent in parents:
        for release in api.pages(parent+"/releases","releases",100):
            require(release.get("version",{}).get("name")!=name,"This version is referenced by a release.")


def find_version(api,bundle):
    statefile=CACHE/"version.json"
    if statefile.exists():
        state=json.loads(statefile.read_bytes())
        require(state["identity"]==bundle.identity,"Saved version belongs to different content or ServingConfig.")
        current=api.request("GET",API+"/"+version_name(state["name"]),optional=True)
        if current and current["status"] in ("FINALIZED","CREATED"):
            require(match(current,bundle),"Saved cloud version does not match this build.")
            return current
    matches=[v for v in api.pages(VERSIONS,"versions",100) if v.get("status") in ("CREATED","FINALIZED") and match(v,bundle)]
    if matches:
        version=max(matches,key=lambda v:(v["status"]=="FINALIZED",v.get("createTime","")))
    else:
        # Do not blindly retry a create whose response could have been lost. On rerun the labels recover it.
        version=api.request("POST",API+"/"+VERSIONS,retry=False,json={"config":bundle.config,"labels":bundle.labels})
    require(match(version,bundle) and version["status"] in ("CREATED","FINALIZED"),"Unexpected staged version response.")
    write_atomic(statefile,canonical({"identity":bundle.identity,"name":version_name(version["name"])}))
    return version


def checked_upload_url(value,name):
    url=urlsplit(value)
    require(url.scheme=="https" and url.netloc=="upload-firebasehosting.googleapis.com" and
            url.path=="/upload/"+name+"/files" and not url.query and not url.fragment,
            "Unexpected upload endpoint for the staged version.")
    return value


def upload_bundle(api,bundle,name,workers):
    items=list(bundle.files.items())
    sent=set()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for offset in range(0,len(items),1000):
            batch=dict(items[offset:offset+1000])
            answer=api.request("POST",API+"/"+name+":populateFiles",json={"files":batch})
            needed=set(answer.get("uploadRequiredHashes",[]))
            require(needed <= set(batch.values()),"Hosting requested an unknown upload hash.")
            if needed:
                base=checked_upload_url(answer["uploadUrl"],name)
                def put(h):
                    if bundle.source_paths:
                        packed=gzip.compress(bundle.source_paths[h].read_bytes(),compresslevel=9,mtime=0)
                    else:
                        packed=(CACHE/"blobs"/h).read_bytes()
                    require(digest(packed)==h and len(packed)==bundle.sizes[h],"Upload cache hash mismatch.")
                    api.request("POST",base+"/"+h,data=packed)
                iterator=iter(sorted(needed))
                pending=set()
                while True:
                    while len(pending) < workers*2:
                        h=next(iterator,None)
                        if h is None: break
                        pending.add(pool.submit(put,h))
                    if not pending: break
                    done,pending=wait(pending,return_when=FIRST_COMPLETED)
                    for task in done: task.result()
                sent.update(needed)
            print(f"Populated {min(offset+1000,len(items)):,}/{len(items):,} paths; uploaded {len(sent):,} unique blobs this run.",flush=True)


def verify_paths(api,name,bundle):
    for attempt in range(4):
        observed={}
        reserved={}
        active=True
        for row in api.pages(name+"/files","files",1000):
            path="/"+row["path"].lstrip("/")
            if path in ('/__/firebase/init.js', '/__/firebase/init.json'):
                require(path not in reserved and HEX.fullmatch(row['hash']), 'Invalid reserved Firebase path.')
                reserved[path]=row['hash']
                active=active and row.get('status')=='ACTIVE'
                continue
            require(path not in observed and bundle.files.get(path)==row["hash"],
                    "Hosting returned a duplicate, unexpected, or mismatched file: "+path)
            observed[path]=row["hash"]
            active=active and row.get("status")=="ACTIVE"
        if active and observed==bundle.files: return reserved
        if attempt!=3: time.sleep(2**(attempt+1))
    raise RuntimeError("Hosting file map did not yet show every expected path and hash as ACTIVE.")


def stage(bundle,workers):
    api=Firebase()
    version=find_version(api,bundle)
    name=version_name(version["name"])
    print("Staging version",name,flush=True)
    ensure_unreleased(api,name)
    if version["status"]=="CREATED":
        upload_bundle(api,bundle,name,workers)
        verify_paths(api,name,bundle)
        api.request("PATCH",API+"/"+name,params={"updateMask":"status"},json={"status":"FINALIZED"})
    final=api.request("GET",API+"/"+name)
    require(final["status"]=="FINALIZED" and match(final,bundle),"Final version status/config/labels differ.")
    reserved=verify_paths(api,name,bundle)
    ensure_unreleased(api,name)
    # The versions.get response can omit aggregate usage on an unreleased version.
    # verify_paths above enumerates and verifies every individual file and digest.
    reported_count=int(final['fileCount']) if 'fileCount' in final else None
    if reported_count is not None:
        require(reported_count in (EXPECTED_COUNT,EXPECTED_COUNT+len(reserved)),"Final Hosting file count differs.")
    stored=int(final['versionBytes']) if 'versionBytes' in final else None
    metrics=bundle.totals()
    basis=[key for key,value in metrics.items() if value==stored]
    if stored is not None:
        require(stored>0,"Final Hosting version has no stored bytes.")
    receipt={"name":name,"status":"FINALIZED","unreleased":True,"sha256":FINGERPRINT,"identity":bundle.identity,
             "fileCount":EXPECTED_COUNT,"firebaseReservedFiles":reserved,"providerFileCount":reported_count,
             "versionBytes":stored,"storedByteBasis":basis,"verifiedLocalBytes":metrics}
    write_atomic(CACHE/"verified.json",canonical(receipt))
    print(json.dumps(receipt,indent=2),flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check-only",action="store_true",help="Fingerprint and gzip the allowlisted bundle locally.")
    mode.add_argument("--stage",action="store_true",help="Stage and finalize the pinned version without publishing.")
    parser.add_argument("--sha256",required=True,help="Digest printed by stage_citywide.py.")
    parser.add_argument("--workers",type=int,choices=range(1,33),default=16,metavar="1..32")
    parser.add_argument("--stream",action="store_true",help="Compress and hash files on demand without storing another local copy.")
    args=parser.parse_args()
    metadata = json.loads(RECEIPT.read_bytes())
    FINGERPRINT = metadata["sha256"]
    require(HEX.fullmatch(FINGERPRINT) and args.sha256 == FINGERPRINT, "Prepared release digest differs.")
    EXPECTED_COUNT, EXPECTED_BYTES = metadata["files"], metadata["bytes"]
    CACHE = ROOT / "tmp/firebase-hosting-stage" / PROJECT / FINGERPRINT
    with single_runner():
        bundle=prepare_bundle(args.stream)
        print(json.dumps({"sha256":FINGERPRINT,"files":len(bundle.files),"uniqueBlobs":len(bundle.sizes),
                          "bundle":bundle.identity,"byteTotals":bundle.totals()}),flush=True)
        if args.stage: stage(bundle,args.workers)
