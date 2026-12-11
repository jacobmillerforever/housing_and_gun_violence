"""Deploy the allowlisted read-only gateway as an IAM-private Cloud Run service."""
import argparse
import json
import subprocess
from pathlib import Path
import requests

from stage_city_evidence import ENV, CLI, PROJECT, BUCKET, PREFIX, auth

SERVICE="lotbylot-evidence"
REGION="us-central1"
RESEARCH_BUCKET="project-caafc333-0da1-4781-8c8-parcel-runs"
SOURCE_PREFIXES=["inference-cache/parcel-images-v2-v1/","cmap-training-sample-v1-20261027/imagery/","site-state-context-v2-20261027/wide/"]


def command(args):
    # CLI handles token refresh and never emits bearer tokens for these commands.
    proc=subprocess.run([str(CLI),*args,"--project",PROJECT,"--quiet"],env=ENV,check=True,
                        text=True,stdout=subprocess.PIPE)
    return proc.stdout.strip()


def ensure_account(id):
    email=f"{id}@{PROJECT}.iam.gserviceaccount.com"
    url="https://iam.googleapis.com/v1/projects/"+PROJECT+"/serviceAccounts"
    check=requests.get(url+"/"+email,headers=auth(),timeout=30)
    if check.status_code==404:
        made=requests.post(url,headers=auth(),json={"accountId":id,"serviceAccount":{"displayName":
             "Lot by Lot image gateway" if id==SERVICE else "Lot by Lot private gateway build"}},timeout=30)
        if made.status_code!=409:
            made.raise_for_status()
    else:
        check.raise_for_status()
    return email


def ensure_bucket_read(bucket,prefixes,email):
    url=f"https://storage.googleapis.com/storage/v1/b/{bucket}/iam"
    wanted={"title":"lotbylot_verified_parcel_images" if bucket==RESEARCH_BUCKET else "lotbylot_citywide_release",
            "expression":" || ".join(f'resource.name.startsWith("projects/_/buckets/{bucket}/objects/{prefix}")' for prefix in prefixes)}
    for attempt in range(5):
        read=requests.get(url,headers=auth(),params={"optionsRequestedPolicyVersion":"3"},timeout=30)
        read.raise_for_status()
        policy=read.json()
        role="roles/storage.objectViewer"
        member="serviceAccount:"+email
        for binding in policy["bindings"]:
            if binding.get("role")==role and binding.get("condition",{}).get("title")==wanted["title"]:
                if binding["condition"].get("expression")!=wanted["expression"]:
                    raise ValueError("An existing access condition differs; review its scope")
                if member in binding["members"]:
                    return
                binding["members"].append(member)
                break
        else:
            policy["bindings"].append({"role":role,"members":[member],"condition":wanted})
        assert policy.get("etag")
        policy["version"]=3
        put=requests.put(url,headers=auth(),json=policy,timeout=30)
        if put.status_code in (409,412):
            continue
        put.raise_for_status()
        print("Verified restricted reader on "+bucket,flush=True)
        return
    raise RuntimeError("Concurrent IAM updates")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision-only",action="store_true")
    args=parser.parse_args()
    if args.revision_only:
        runtime=f"{SERVICE}@{PROJECT}.iam.gserviceaccount.com"
        builder=f"lotbylot-build@{PROJECT}.iam.gserviceaccount.com"
    else:
        runtime=ensure_account(SERVICE)
        builder=ensure_account("lotbylot-build")
        ensure_bucket_read(BUCKET,[PREFIX],runtime)
        ensure_bucket_read(RESEARCH_BUCKET,SOURCE_PREFIXES,runtime)
        # Separate build identity has no access to the original research bucket.
        command(["projects","add-iam-policy-binding",PROJECT,"--member","serviceAccount:"+builder,
                 "--role","roles/run.builder","--condition=None","--format=none"])
    location=Path(__file__).resolve().parent/"evidence-gateway"
    command(["run","deploy",SERVICE,"--source",str(location),"--region",REGION,
             "--build-service-account",f"projects/{PROJECT}/serviceAccounts/{builder}",
             "--service-account",runtime,"--no-allow-unauthenticated","--min","0","--max","4",
             "--concurrency","8","--memory","512Mi","--cpu","1","--timeout","100","--format=none"])
    info=json.loads(command(["run","services","describe",SERVICE,"--region",REGION,"--format=json"]))
    policy=json.loads(command(["run","services","get-iam-policy",SERVICE,"--region",REGION,"--format=json"]))
    assert not any(m in ("allUsers","allAuthenticatedUsers") for row in policy.get("bindings",[]) for m in row["members"])
    assert info["spec"]["template"]["spec"]["serviceAccountName"]==runtime
    assert info["metadata"].get("annotations",{}).get("run.googleapis.com/invoker-iam-disabled")!="true"
    print(f"Verified private service {info['status']['url']} revision {info['status']['latestReadyRevisionName']}",flush=True)


if __name__=="__main__":
    main()
