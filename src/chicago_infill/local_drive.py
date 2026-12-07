"""User OAuth and verified file uploads for a Windows laptop.

Secrets live in Windows Credential Manager, never in the upload journal. The
journal reserves a Drive file ID before sending bytes, so retrying the same
content cannot create another completed copy. A new process restarts an
unfinished file; transient errors within a process resume at the last chunk.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

SCOPES = ["https://www.googleapis.com/auth/drive.file"]
TOKEN_URI = "https://oauth2.googleapis.com/token"
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
VAULT_SERVICE = "chicago-infill.google-drive"
VAULT_USER = "desktop-oauth-v1"
FOLDER_NAME = "chicago_parcel_images"
FOLDER_MIME = "application/vnd.google-apps.folder"
FILE_FIELDS = "id,name,size,md5Checksum,parents,trashed,webViewLink"


class DriveSetupError(Exception):
    """A message safe to display without credential material."""


class WindowsTokenStore:
    def __init__(self):
        if os.name != "nt":
            raise DriveSetupError("This connection uses Windows Credential Manager; run it on your Windows laptop.")
        # Select the OS vault explicitly; do not allow a plaintext fallback.
        from keyring.backends.Windows import WinVaultKeyring
        self.backend = WinVaultKeyring()

    def load(self):
        raw = self.backend.get_password(VAULT_SERVICE, VAULT_USER)
        return json.loads(raw) if raw else None

    def save(self, credentials):
        if not credentials.refresh_token or not credentials.has_scopes(SCOPES):
            raise DriveSetupError("Drive permission or offline access was not granted. Run login again.")
        # Access tokens and long credential JSON blobs are unnecessary at rest.
        payload = {"refresh_token": credentials.refresh_token,
                   "client_id": credentials.client_id,
                   "client_secret": credentials.client_secret}
        self.backend.set_password(VAULT_SERVICE, VAULT_USER, json.dumps(payload, separators=(",", ":")))


def read_desktop_client(path: Path, repository: Path):
    path = path.expanduser().resolve()
    if path.is_relative_to(repository.resolve()):
        raise DriveSetupError("Keep the OAuth client JSON outside this repository (for example, in Downloads).")
    if not path.is_file():
        raise DriveSetupError("OAuth client JSON was not found. Download a Desktop app client from Google Cloud Console.")
    try:
        client = json.loads(path.read_text(encoding="utf-8-sig"))["installed"]
        client_id, secret = client["client_id"], client["client_secret"]
        if not isinstance(client_id, str) or not client_id.endswith(".apps.googleusercontent.com"):
            raise ValueError()
        if not isinstance(secret, str) or not secret:
            raise ValueError()
    except (KeyError, ValueError, TypeError):
        raise DriveSetupError("Expected a Google OAuth Desktop app JSON, not an API key, web client, or service account.") from None
    # Pin Google's endpoints instead of trusting URLs in an imported JSON.
    return {"installed": {"client_id": client_id, "client_secret": secret,
                          "auth_uri": AUTH_URI, "token_uri": TOKEN_URI}}


def login(path: Path, repository: Path, store=None):
    from google_auth_oauthlib.flow import InstalledAppFlow
    store = store or WindowsTokenStore()
    flow = InstalledAppFlow.from_client_config(
        read_desktop_client(path, repository), SCOPES,
        autogenerate_code_verifier=True,
    )
    creds = flow.run_local_server(
        host="127.0.0.1", port=0, open_browser=True, timeout_seconds=300,
        authorization_prompt_message="Finish Google sign-in in the browser window (waiting up to five minutes).",
        success_message="Google Drive sign-in finished. Close this tab and return to PowerShell.",
        access_type="offline", prompt="consent select_account",
    )
    store.save(creds)
    return creds


def credentials_from_store(store=None):
    if os.name != "nt" and os.environ.get("PARCEL_CLOUD_WORKER") == "1":
        # Only the attached, explicitly shared service account is used on the VM.
        # User refresh tokens never leave Windows Credential Manager.
        import google.auth
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/drive.readonly"])
        return credentials
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google.auth.exceptions import RefreshError, TransportError
    store = store or WindowsTokenStore()
    saved = store.load()
    if not saved:
        raise DriveSetupError("No saved Google sign-in for this Windows user. Run the login command in your own PowerShell terminal.")
    creds = Credentials(token=None, refresh_token=saved["refresh_token"],
                        client_id=saved["client_id"], client_secret=saved["client_secret"],
                        token_uri=TOKEN_URI, scopes=SCOPES)
    try:
        transport = Request()
        def bounded_request(*args, **kwargs):
            kwargs["timeout"] = 15
            return transport(*args, **kwargs)
        try:
            creds.refresh(bounded_request)
        except TransportError:
            # Google's documented legacy token endpoint remains available when
            # the oauth2.googleapis.com address cannot be reached locally.
            creds = creds.with_token_uri("https://www.googleapis.com/oauth2/v4/token")
            creds.refresh(bounded_request)
    except RefreshError:
        raise DriveSetupError("Google sign-in expired or was revoked. Run login again. Testing-mode grants expire after seven days.") from None
    store.save(creds)
    return creds


def drive_service(credentials):
    from google_auth_httplib2 import AuthorizedHttp
    from googleapiclient.discovery import build
    from googleapiclient.http import build_http
    # Google's factory leaves HTTP 308 for the resumable-upload handler instead
    # of treating it as a redirect that must have a Location header.
    transport = build_http()
    transport.timeout = 60
    return build("drive", "v3", http=AuthorizedHttp(credentials, http=transport),
                 cache_discovery=False)


def profile(service):
    return service.about().get(fields="user(displayName,emailAddress,permissionId),storageQuota").execute(num_retries=3)


def atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=path.name + ".", suffix=".tmp", delete=False) as f:
        json.dump(value, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
        temporary = Path(f.name)
    for attempt in range(6):
        try:
            temporary.replace(path)
            break
        except PermissionError as exc:
            # Windows readers/scanners can briefly deny replacement of an
            # otherwise writable checkpoint. Retry the same durable temp file;
            # never truncate the old checkpoint or bypass the OS restriction.
            if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 5:
                raise
            time.sleep(min(0.1 * 2 ** attempt, 1.0))


@contextmanager
def locked_state(path: Path, *, busy_message="Another Drive upload is using this journal. Wait for it to finish."):
    """OS releases this single-process journal lock even if an upload crashes."""
    if os.name == "nt":
        import msvcrt
    else:
        import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as lock:
        lock.seek(0, 2)
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise DriveSetupError(busy_message) from None
        try:
            yield
        finally:
            lock.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def load_state(path: Path, identity: str):
    state = json.loads(path.read_text()) if path.exists() else {"identity": identity, "uploads": {}}
    if state.get("identity") != identity:
        raise DriveSetupError("This journal belongs to another Google account or OAuth client. Use a separate --state path.")
    return state


def remote_file(service, file_id, fields=FILE_FIELDS):
    from googleapiclient.errors import HttpError
    try:
        return service.files().get(fileId=file_id, fields=fields).execute(num_retries=3)
    except HttpError as e:
        if e.resp.status == 404:
            return None
        raise


def ensure_folder(service, state, state_path):
    if state.get("folder_id"):
        folder = remote_file(service, state["folder_id"], "id,name,mimeType,trashed,webViewLink,capabilities(canAddChildren)")
        if (not folder or folder.get("trashed") or folder.get("mimeType") != FOLDER_MIME
                or not folder.get("capabilities", {}).get("canAddChildren")):
            raise DriveSetupError("The saved project folder is missing or not writable; no replacement folder was created.")
        return folder
    # Recover a folder created just before a lost local checkpoint.
    q = "trashed=false and mimeType='application/vnd.google-apps.folder' and appProperties has { key='chicago_infill' and value='parcel_images_v1' }"
    folders = service.files().list(q=q, spaces="drive", pageSize=100,
                                  fields="files(id,name,webViewLink),nextPageToken").execute(num_retries=3)
    if len(folders.get("files", [])) > 1 or folders.get("nextPageToken"):
        raise DriveSetupError("Multiple app-created project folders exist. Resolve them before choosing a destination.")
    if folders.get("files"):
        folder = folders["files"][0]
    else:
        folder = service.files().create(body={"name": FOLDER_NAME, "mimeType": FOLDER_MIME,
            "appProperties": {"chicago_infill": "parcel_images_v1"}},
            fields="id,name,webViewLink").execute()
    state["folder_id"] = folder["id"]
    atomic_json(state_path, state)
    return ensure_folder(service, state, state_path)


def file_hashes(path: Path):
    sha, md5 = hashlib.sha256(), hashlib.md5(usedforsecurity=False)
    size = 0
    with path.open("rb") as f:
        while chunk := f.read(8 * 1024 * 1024):
            sha.update(chunk)
            md5.update(chunk)
            size += len(chunk)
    return {"sha256": sha.hexdigest(), "md5": md5.hexdigest(), "size": size}


def verify_file(remote, expected, parent, name):
    if (not remote or remote.get("trashed") or remote.get("name") != name
            or parent not in remote.get("parents", [])
            or int(remote.get("size", -1)) != expected["size"]
            or remote.get("md5Checksum") != expected["md5"]):
        raise DriveSetupError("Drive file verification failed (name, folder, size, or checksum). Local data were retained.")


def upload_file(service, path: Path, state, state_path, progress=print):
    from googleapiclient.http import MediaFileUpload
    from googleapiclient.errors import HttpError
    path = path.resolve()
    if not path.is_file():
        raise DriveSetupError("Upload source is not a file.")
    # Explicit CLI input, but keep common credential files out of dataset uploads.
    if path.name.lower() in {"credentials.json", "token.json", ".env"} or path.name.lower().startswith(("client_secret", "oauth-client")):
        raise DriveSetupError("Refusing to upload a credential file as dataset content.")
    expected = file_hashes(path)
    if expected["size"] == 0:
        raise DriveSetupError("Upload source is empty.")
    parent = ensure_folder(service, state, state_path)["id"]
    key = hashlib.sha256(json.dumps([parent, path.name, expected["sha256"]]).encode()).hexdigest()
    receipt = state["uploads"].get(key)
    if receipt:
        remote = remote_file(service, receipt["id"])
        if remote:
            verify_file(remote, expected, parent, path.name)
            receipt["verified"] = True
            atomic_json(state_path, state)
            return {"action": "already_uploaded", "file": remote}
        if receipt.get("verified"):
            raise DriveSetupError("A previously verified upload is no longer accessible. No replacement was created.")
    else:
        file_id = service.files().generateIds(count=1, space="drive", type="files").execute(num_retries=3)["ids"][0]
        receipt = {"id": file_id, "name": path.name, **expected, "verified": False}
        state["uploads"][key] = receipt
        atomic_json(state_path, state)
    media = MediaFileUpload(str(path), mimetype="application/octet-stream", chunksize=8 * 1024 * 1024, resumable=True)
    request = service.files().create(body={"id": receipt["id"], "name": path.name,
        "parents": [parent], "appProperties": {"sha256": expected["sha256"]}},
        media_body=media, fields=FILE_FIELDS)
    try:
        result = None
        while result is None:
            status, result = request.next_chunk(num_retries=5)
            if status:
                progress(f"Uploaded {status.progress():.0%}")
    except HttpError as e:
        # The last chunk may have succeeded before a connection was lost.
        if e.resp.status != 409:
            raise
    finally:
        media.stream().close()
    remote = remote_file(service, receipt["id"])
    verify_file(remote, expected, parent, path.name)
    receipt["verified"] = True
    atomic_json(state_path, state)
    return {"action": "uploaded", "file": remote}
