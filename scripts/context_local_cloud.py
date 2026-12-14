"""Use the project SDK login when present, or Google Application Default Credentials."""
import os
from pathlib import Path
import subprocess
import threading
import time

import requests
from context_cloud_common import Cloud


ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / "tmp/gcloud-sdk/google-cloud-sdk"
PYTHON = SDK / "platform/bundledpython/python.exe"
CONFIG = ROOT / "data/local/gcloud"


class Session:
    """Range reads for the private archive without importing the retired acquisition stack."""

    def __init__(self):
        self.store = self
        self.lock = threading.Lock()
        self.token = None
        self.expires = 0

    def _headers(self):
        with self.lock:
            if time.monotonic() >= self.expires:
                env = dict(os.environ, CLOUDSDK_CONFIG=str(CONFIG))
                env.setdefault("CLOUDSDK_AUTH_TOKEN_HOST", "https://www.googleapis.com/oauth2/v4/token")
                result = subprocess.run([str(PYTHON), str(SDK / "lib/gcloud.py"), "auth", "print-access-token"],
                                        env=env, capture_output=True, text=True, timeout=90, check=True)
                self.token = result.stdout.strip()
                self.expires = time.monotonic() + 300
            return {"Authorization": "Bearer " + self.token}

    def authorized(self, call):
        headers = self._headers()
        response = call(headers)
        if response.status_code != 401:
            return response
        response.close()
        with self.lock:
            if headers["Authorization"] == "Bearer " + self.token:
                self.expires = 0
        return call(self._headers())

    def request(self, method, url, **kwargs):
        headers = kwargs.pop("headers", {})
        return self.authorized(lambda auth: requests.request(method, url, headers={**headers, **auth}, **kwargs))

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)


class LocalCloud(Cloud):
    def __init__(self, bucket):
        if (PYTHON.is_file() and CONFIG.is_dir() and not os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
                and os.getenv("PARCEL_CLOUD_WORKER") != "1"):
            self.session = Session()
            self.bucket = bucket
        else:
            super().__init__(bucket)
