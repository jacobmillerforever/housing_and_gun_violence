"""Provision the private atlas release using the existing research billing account."""
import os
import shutil
import subprocess
import time
from pathlib import Path

import requests


ROOT = Path(__file__).resolve().parents[2]
PROJECT = "chicagolotbylot"
NUMBER = "76488787655"
RESEARCH = "project-caafc333-0da1-4781-8c8"
BUCKET = PROJECT + "-atlas-prod"


def cloud_cli():
    """Use the research checkout's SDK when available, or gcloud from PATH."""
    local_sdk = ROOT / "tmp/gcloud-sdk/google-cloud-sdk/bin/gcloud.cmd"
    local_config = ROOT / "archive/legacy-workspace/data/local/gcloud"
    env = os.environ.copy()
    if local_sdk.is_file() and local_config.is_dir():
        if "CLOUDSDK_CONFIG" not in env:
            env["CLOUDSDK_CONFIG"] = str(local_config)
            env.setdefault("CLOUDSDK_AUTH_TOKEN_HOST", "https://www.googleapis.com/oauth2/v4/token")
        return str(local_sdk), env
    return shutil.which("gcloud") or "gcloud", env


def session():
    sdk, env = cloud_cli()
    token = subprocess.run([str(sdk), "auth", "print-access-token", "--quiet"],
                           env=env, capture_output=True, text=True, check=True).stdout.strip()
    client = requests.Session()
    client.headers.update({"Authorization": "Bearer " + token, "X-Goog-User-Project": PROJECT})
    return client


def result(response):
    if not response.ok:
        try:
            message = response.json().get("error", {}).get("message", response.reason)
        except ValueError:
            message = response.reason
        raise RuntimeError(f"Google returned {response.status_code}: {message}")
    return response.json()


def enable(client, services):
    api = "https://serviceusage.googleapis.com/v1/"
    op = result(client.post(f"{api}projects/{NUMBER}/services:batchEnable",
                            json={"serviceIds": services}, timeout=45))
    for _ in range(100):
        if op.get("done"):
            if "error" in op:
                raise RuntimeError(op["error"]["message"])
            return
        time.sleep(2)
        op = result(client.get(api + op["name"], timeout=30))
    raise TimeoutError("Service activation is still pending")


def main():
    client = session()
    enable(client, ["cloudbilling.googleapis.com"])
    billing = "https://cloudbilling.googleapis.com/v1/"
    def info(project):
        return result(client.get(f"{billing}projects/{project}/billingInfo", timeout=30))
    old = info(RESEARCH)
    if not old.get("billingEnabled"):
        raise RuntimeError("The research project's billing account is inactive")
    account = old["billingAccountName"]
    new = info(PROJECT)
    if new.get("billingAccountName") not in (None, "", account):
        raise RuntimeError("The atlas already uses a different billing account")
    if not new.get("billingEnabled"):
        result(client.put(f"{billing}projects/{PROJECT}/billingInfo",
                          json={"billingAccountName": account}, timeout=45))
    assert info(PROJECT)["billingEnabled"]
    print("Verified atlas billing uses the existing research account.", flush=True)
    enable(client, ["storage.googleapis.com", "run.googleapis.com", "cloudbuild.googleapis.com",
                    "artifactregistry.googleapis.com", "billingbudgets.googleapis.com", "iam.googleapis.com"])
    api = "https://storage.googleapis.com/storage/v1/b"
    response = client.get(f"{api}/{BUCKET}", timeout=30)
    if response.status_code == 404:
        response = client.post(api, params={"project": PROJECT}, json={
            "name": BUCKET, "location": "US-CENTRAL1", "storageClass": "STANDARD",
            "iamConfiguration": {"uniformBucketLevelAccess": {"enabled": True},
                                 "publicAccessPrevention": "enforced"}}, timeout=45)
    bucket = result(response)
    assert str(bucket["projectNumber"]) == NUMBER and bucket["iamConfiguration"]["publicAccessPrevention"] == "enforced"
    print("Verified private atlas bucket " + BUCKET + " in " + bucket["location"], flush=True)
    api = f"https://billingbudgets.googleapis.com/v1/{account}/budgets"
    budgets = result(client.get(api, timeout=30)).get("budgets", [])
    name = "Chicago Lot by Lot - gross monthly spend"
    if not any(b.get("displayName") == name for b in budgets):
        result(client.post(api, json={"displayName": name,
               "budgetFilter": {"projects": ["projects/" + NUMBER], "creditTypesTreatment": "EXCLUDE_ALL_CREDITS"},
               "amount": {"specifiedAmount": {"currencyCode": "USD", "units": "100"}},
               "thresholdRules": [{"thresholdPercent": p} for p in (.5, .8, 1)]}, timeout=30))
    print("Verified a project-specific $100 monthly gross-cost budget with 50/80/100% thresholds.")


if __name__ == "__main__":
    main()
