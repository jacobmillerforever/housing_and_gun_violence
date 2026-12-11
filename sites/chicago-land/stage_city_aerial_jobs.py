"""Run bounded parallel jobs for the eleven years available from dated public imagery services."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import tarfile
import time

from provision_citywide import BUCKET, NUMBER, PROJECT, ROOT, result, session


REGION = "us-central1"
YEARS = [*range(2011, 2020), 2021, 2023]
SITE = Path(__file__).resolve().parent
RELEASE = "releases/citywide-2010-2025-v1/"
REPO = "atlas-imagery"
STATE = ROOT / "tmp/chicago-citywide-aerial/cloud-jobs"
BUILDER = "lotbylot-imagery-build"
RUNNER = "lotbylot-imagery"
AR = "https://artifactregistry.googleapis.com/v1/"
REPO_PATH = f"projects/{PROJECT}/locations/{REGION}/repositories/{REPO}"
RUN = "https://run.googleapis.com/v2/"
JOBS = f"projects/{PROJECT}/locations/{REGION}/jobs"
CLOUD_BUILD = f"https://cloudbuild.googleapis.com/v1/projects/{PROJECT}/locations/{REGION}/builds"
DOCKER = """FROM python:3.12-slim
WORKDIR /worker
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 && rm -rf /var/lib/apt/lists/*
RUN python -m pip install --no-cache-dir numpy Pillow pyproj 'shapely>=2.1' rasterio requests certifi google-auth google-cloud-storage
COPY . .
ENV CITY_AERIAL_BOUNDARY=/worker/city.json CITY_AERIAL_WORK=/tmp/work CITY_AERIAL_OUTPUT=/tmp/display CITY_AERIAL_CLOUD_WORKER=1 PYTHONUNBUFFERED=1 GDAL_CACHEMAX=128
RUN python -c "import rasterio.warp; import build_city_aerials as a; assert len(a.grid(16)) > 3000"
ENTRYPOINT ["python", "task.py"]
"""
TASK = """import os
import subprocess
import sys
if os.environ.get("CITY_REPAIR"):
    import recover_aerial_windows
    recover_aerial_windows.main()
    sys.exit(0)
years = os.environ["CITY_AERIAL_YEARS"].split(",")
index = int(os.environ["CLOUD_RUN_TASK_INDEX"])
subprocess.run([sys.executable, "build_city_aerials.py", "--years", years[index],
                "--workers", "2", "--step", "4", "--stage"], check=True)
"""


def request(client, method, url, **kwargs):
    return client.request(method, url, timeout=55, **kwargs)


def ensure_account(client, account):
    email = f"{account}@{PROJECT}.iam.gserviceaccount.com"
    parent = f"https://iam.googleapis.com/v1/projects/{PROJECT}/serviceAccounts"
    answer = request(client, "GET", f"{parent}/{email}")
    if answer.status_code == 404:
        answer = request(client, "POST", parent, json={"accountId": account, "serviceAccount": {"displayName": account}})
    if result(answer)["email"] != email:
        raise ValueError("Unexpected service identity")
    return email


def grant(client, target, member, role, condition=None, storage=False):
    for attempt in range(8):
        if storage:
            policy = result(request(client, "GET", target, params={"optionsRequestedPolicyVersion": 3}))
        elif target.startswith(AR):
            policy = result(request(client, "GET", target + ":getIamPolicy",
                                    params={"options.requestedPolicyVersion": 3}))
        else:
            policy = result(request(client, "POST", target + ":getIamPolicy",
                                    json={"options": {"requestedPolicyVersion": 3}}))
        policy["version"] = 3
        bindings = policy.setdefault("bindings", [])
        b = next((b for b in bindings if b["role"] == role and b.get("condition") == condition), None)
        if b is None:
            b = {"role": role, "members": []}
            if condition:
                b["condition"] = condition
            bindings.append(b)
        if member in b["members"]:
            return
        b["members"].append(member)
        answer = (request(client, "PUT", target, json=policy) if storage else
                  request(client, "POST", target + ":setIamPolicy", json={"policy": policy}))
        if answer.status_code in (409, 412) and attempt < 7:
            time.sleep(2)
            continue
        result(answer)
        return


def configure(client):
    build, job = (ensure_account(client, name) for name in (BUILDER, RUNNER))
    project = "https://cloudresourcemanager.googleapis.com/v1/projects/" + PROJECT
    grant(client, project, "serviceAccount:" + build, "roles/logging.logWriter")
    repo = request(client, "GET", AR + REPO_PATH)
    if repo.status_code == 404:
        parent = REPO_PATH.rsplit("/", 1)[0]
        result(request(client, "POST", AR + parent, params={"repositoryId": REPO},
                       json={"format": "DOCKER", "description": "Citywide imagery batch renderer"}))
        for _ in range(35):
            time.sleep(2)
            repo = request(client, "GET", AR + REPO_PATH)
            if repo.ok:
                break
    result(repo)
    grant(client, AR + REPO_PATH, "serviceAccount:" + build, "roles/artifactregistry.writer")
    iam = f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/iam"
    def scope(path, name):
        return {"title": name, "expression":
                f"resource.name.startsWith('projects/_/buckets/{BUCKET}/objects/{path}')"}
    grant(client, iam, "serviceAccount:" + build, "roles/storage.objectViewer",
          scope("build-inputs/imagery/", "read-imagery-build-input"), True)
    for role in ("roles/storage.objectCreator", "roles/storage.objectViewer"):
        grant(client, iam, "serviceAccount:" + job, role, scope(RELEASE+"citywide/aerial/", "dated-aerial-output"), True)
        grant(client, iam, "serviceAccount:" + job, role, scope("build-scratch/imagery-2023-v1/", "2023-window-checkpoints"), True)
    print("Verified dedicated build and job identities with scoped storage access.", flush=True)


def sources(repair=False):
    names = ["build_city_aerials.py", "city_aerial_sources.py"]
    if repair:
        names.append("recover_aerial_windows.py")
    files = {name:(SITE/name).read_bytes() for name in names}
    boundary = ROOT / "data/raw/chicago_boundary/2026-09-21T1742082155150000-1f7917/sample.json"
    files.update({"Dockerfile": DOCKER.encode(), "task.py": TASK.encode(), "city.json":boundary.read_bytes()})
    if repair:
        files["2023-original-catalog.json"] = (STATE.parent/"catalog/naip-2023.json").read_bytes()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in sorted(files.items()):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return buf.getvalue()


def image_build(client, repair=False):
    raw = sources(repair)
    key = hashlib.sha256(raw).hexdigest()[:16]
    ref = f"{REGION}-docker.pkg.dev/{PROJECT}/{REPO}/renderer:{key}"
    cache = STATE / f"build-{key}.json"
    if cache.exists():
        bid = json.loads(cache.read_bytes())["id"]
    else:
        obj = f"build-inputs/imagery/{key}.tar.gz"
        import gzip
        response = request(client, "POST", f"https://storage.googleapis.com/upload/storage/v1/b/{BUCKET}/o",
                         params={"uploadType":"media","name":obj,"ifGenerationMatch":0},
                         headers={"Content-Type":"application/gzip"}, data=gzip.compress(raw,mtime=0))
        if response.status_code != 412:
            result(response)
        build = {"source":{"storageSource":{"bucket":BUCKET,"object":obj}}, "images":[ref],
                 "steps":[{"name":"gcr.io/cloud-builders/docker","args":["build","-t",ref,"."]}],
                 "serviceAccount":f"projects/{PROJECT}/serviceAccounts/{BUILDER}@{PROJECT}.iam.gserviceaccount.com",
                 "options":{"logging":"CLOUD_LOGGING_ONLY"}, "timeout":"600s"}
        response = result(request(client, "POST", CLOUD_BUILD, json=build))
        bid = response["metadata"]["build"]["id"]
        cache.write_text(json.dumps({"id":bid}))
    for _ in range(135):
        item = result(request(client, "GET", CLOUD_BUILD + "/" + bid))
        if item["status"] == "SUCCESS":
            digest = item["results"]["images"][0]["digest"]
            if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
                raise ValueError("Missing renderer image digest")
            return ref.split(":")[0] + "@" + digest, key
        if item["status"] not in ("QUEUED", "WORKING", "PENDING"):
            raise RuntimeError(f"Cloud Build {bid} {item['status']}: {item.get('failureInfo')}")
        time.sleep(5)
    raise TimeoutError("Image build still pending")


def run(client, image, key, years, repair=None):
    assert years and len(set(years)) == len(years) and all(y in YEARS for y in years)
    selection = ",".join(str(x) for x in years)
    name = "aerial-" + key[:8] + "-" + (repair or hashlib.sha256(selection.encode()).hexdigest()[:6])
    count = 8 if repair=="render" else len(years)
    env = [{"name":"CITY_AERIAL_YEARS","value":selection}]
    if repair:
        env.append({"name":"CITY_REPAIR","value":repair})
    url = RUN + JOBS + "/" + name
    job = request(client, "GET", url)
    if job.status_code == 404:
        job = {"template":{"taskCount":count, "parallelism":count if repair else min(count,4), "template":{
               "serviceAccount":f"{RUNNER}@{PROJECT}.iam.gserviceaccount.com", "maxRetries":1 if repair=="render" else 0,
               "timeout":"1800s" if repair else "5400s", "containers":[{"image":image,"env":env,
                              "resources":{"limits":{"cpu":"2", "memory":"4Gi"}}}]}}}
        result(request(client,"POST", RUN + JOBS,params={"jobId":name},json=job))
        for _ in range(50):
            time.sleep(3)
            job = request(client, "GET", url)
            if job.ok and not job.json().get("reconciling"):
                break
    item = result(job)
    if item.get("terminalCondition",{}).get("state") != "CONDITION_SUCCEEDED":
        raise RuntimeError(f"Job configuration failed: {item.get('terminalCondition')}")
    if not item.get("executionCount"):
        result(request(client,"POST",url+":run",json={}))
    print(f"Cloud Run job {name}: {selection}, {count} bounded tasks",flush=True)
    manifest=STATE/(f"repair-{repair}.json" if repair else "job.json")
    manifest.write_text(json.dumps({"name":name,"years":years if not repair else [2023]*count,"image":image,"key":key}))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup",action="store_true")
    parser.add_argument("--run",nargs="+",type=int,choices=YEARS)
    parser.add_argument("--status",action="store_true")
    parser.add_argument("--logs",action="store_true")
    parser.add_argument("--repair",choices=["render","pack"])
    parser.add_argument("--watch-repair",choices=["render","pack"])
    parser.add_argument("--checkpoints",action="store_true")
    args=parser.parse_args()
    client=session()
    STATE.mkdir(parents=True,exist_ok=True)
    if args.checkpoints:
        data=result(request(client,"GET",f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o",
                    params={"prefix":"build-scratch/imagery-2023-v1/","fields":"items(name,size),nextPageToken",
                            "maxResults":1000}))
        windows=data.get("items",[])
        if data.get("nextPageToken") or any(not w["name"].endswith(".zip") for w in windows):
            raise ValueError("Unexpected checkpoint inventory")
        print(f"{len(windows)}/237 private 2023 windows, {sum(int(w['size']) for w in windows):,} bytes.")
    if args.setup:configure(client)
    if args.run:
        image,key=image_build(client)
        run(client,image,key,args.run)
    if args.repair:
        if args.repair=="pack":
            previous=json.loads((STATE/"repair-render.json").read_bytes())
            image,key=previous["image"],previous["key"]
        else:
            image,key=image_build(client,repair=True)
        run(client,image,key,[2023],args.repair)
    state_path=STATE/(f"repair-{args.watch_repair}.json" if args.watch_repair else "job.json")
    if args.status:
        state=json.loads(state_path.read_bytes())
        name=JOBS+"/"+state["name"]
        latest=result(request(client,"GET",RUN+name))["latestCreatedExecution"]["name"]
        if "/" not in latest:
            latest=name+"/executions/"+latest
        info=result(request(client,"GET",RUN+latest))
        print("Execution",latest.rsplit("/",1)[-1],
              {k:info.get(k,0) for k in ("runningCount","succeededCount","failedCount","cancelledCount")})
        page=result(request(client,"GET",RUN+latest+"/tasks",params={"pageSize":100}))
        for task in sorted(page.get("tasks",[]),key=lambda t:t.get("index",0)):
            term=next((c for c in task.get("conditions",[]) if c.get("type")=="Completed"),{})
            print(state["years"][task.get("index",0)],term.get("state","pending"),
                  term.get("message","") if term.get("state")=="CONDITION_FAILED" else "")
    if args.logs:
        name=json.loads(state_path.read_bytes())["name"]
        body={"resourceNames":["projects/"+PROJECT], "orderBy":"timestamp desc", "pageSize":80,
              "filter":f'resource.type="cloud_run_job" AND resource.labels.job_name="{name}"'}
        entries=result(request(client,"POST","https://logging.googleapis.com/v2/entries:list",json=body)).get("entries",[])
        seen=set()
        for entry in reversed(entries):
            line=entry.get("textPayload","")
            line=re.sub(r"https?://[^\s]+", "[source URL]",line)
            if line and line not in seen:
                seen.add(line)
                print(entry.get("timestamp","")[:19],line[:1200])
