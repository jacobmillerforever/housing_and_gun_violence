"""Serve the citywide atlas on loopback with authenticated reads from its private backend."""
import argparse
import errno
from functools import lru_cache, partial
import gzip
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
import re
import socket
import subprocess
import threading
import time
from urllib.parse import unquote, urlsplit

import requests

from provision_citywide import PROJECT, cloud_cli


class Identity:
    def __init__(self):
        self.value, self.expires = None, 0
        self.lock = threading.Lock()

    def get(self):
        with self.lock:
            if time.monotonic() >= self.expires:
                sdk, env = cloud_cli()
                self.value = subprocess.run([str(sdk), "auth", "print-identity-token", "--project", PROJECT,
                                             "--quiet"], env=env, text=True, capture_output=True,
                                            check=True, timeout=45).stdout.strip()
                self.expires = time.monotonic() + 2700
            return self.value


@lru_cache(maxsize=64)
def gzip_text(path, modified, size):
    return gzip.compress(path.read_bytes(), compresslevel=5, mtime=0)


class AtlasPreview(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, ".webp":"image/webp"}
    service = "https://lotbylot-evidence-76488787655.us-central1.run.app"
    identity = Identity()
    connections = requests.adapters.HTTPAdapter(pool_maxsize=16)
    workers = threading.local()

    def list_directory(self, path):
        self.send_error(404)

    def end_headers(self):
        if getattr(self.server, 'editor', None):
            self.send_header('X-Frame-Options', 'DENY')
        super().end_headers()

    def discard_unread_body(self):
        # Windows can reset a connection before the error reaches the browser if a small POST body remains unread.
        if self.command != 'POST' or self.body_consumed or self.headers.get('Transfer-Encoding'):
            return
        lengths = self.headers.get_all('Content-Length', [])
        if len(lengths) != 1 or not re.fullmatch('[0-9]{1,7}', lengths[0]) or int(lengths[0]) > 1048576:
            return
        previous = self.connection.gettimeout()
        try:
            self.connection.settimeout(0.5)
            self.rfile.read(int(lengths[0]))
        except OSError:
            pass
        finally:
            self.connection.settimeout(previous)
            self.body_consumed = True

    def send_error(self, code, message=None, explain=None):
        if hasattr(self, 'body_consumed'):
            self.discard_unread_body()
        return super().send_error(code, message, explain)

    def serve_local(self):
        path = Path(self.translate_path(self.path))
        if urlsplit(self.path).path.endswith("/"):
            path = path / "index.html"
        encodings = requests.utils.parse_list_header(self.headers.get("Accept-Encoding", ""))
        if "gzip" in encodings and path.suffix.lower() in {".html", ".css", ".js", ".svg", ".json"} and path.is_file():
            stat = path.stat()
            body = gzip_text(path, stat.st_mtime_ns, stat.st_size)
            etag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}-gzip"'
            fresh = self.headers.get("If-None-Match") == etag
            self.send_response(304 if fresh else 200)
            self.send_header("ETag", etag)
            self.send_header("Vary", "Accept-Encoding")
            if not fresh:
                self.send_header("Content-Type", self.guess_type(str(path)))
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not fresh and self.command == "GET":
                self.wfile.write(body)
            return
        return super().do_HEAD() if self.command == "HEAD" else super().do_GET()

    def dispatch(self):
        self.body_consumed = False
        if self.headers.get_all("Host", []) not in ([f"127.0.0.1:{self.server.server_port}"], [f"localhost:{self.server.server_port}"]):
            self.close_connection = True
            return self.send_error(400)
        path = unquote(urlsplit(self.path).path)
        if path.startswith('/__editor/'):
            editor = getattr(self.server, 'editor', None)
            if editor:
                return editor.dispatch(self)
            self.close_connection = True
            return self.send_error(404)
        if self.command == 'POST':
            self.close_connection = True
            return self.send_error(405)
        if not re.fullmatch(r"/[A-Za-z0-9_.% /()-]*", path) or any(x.startswith(".") for x in PurePosixPath(path).parts):
            return self.send_error(404)
        if not path.startswith(("/v1/plots/", "/citywide/")):
            return self.serve_local()
        local = Path(self.directory) / path[1:]
        if self.server.local_assets and path.startswith("/citywide/") and not self.headers.get("Range") and local.is_file():
            return self.serve_local()
        try:
            headers = {"Authorization": "Bearer " + self.identity.get(), "Accept-Encoding": "identity"}
            for header in ("Range", "If-None-Match"):
                if self.headers.get(header):
                    headers[header] = self.headers[header]
            if not hasattr(self.workers, "session"):
                self.workers.session = requests.Session()
                self.workers.session.mount("https://", self.connections)
            with self.workers.session.request(self.command, self.service + path, headers=headers, stream=True,
                                  allow_redirects=False, timeout=(10, 60)) as response:
                self.send_response(response.status_code)
                for key in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Content-Encoding", "ETag"):
                    if key in response.headers:
                        self.send_header(key, response.headers[key])
                self.send_header("Cache-Control", response.headers.get("Cache-Control", "private, max-age=0"))
                if "Content-Length" not in response.headers and self.command == "GET" and response.status_code not in {204, 304}:
                    self.close_connection = True
                    self.send_header("Connection", "close")
                self.end_headers()
                if self.command == "GET":
                    for chunk in response.raw.stream(65536, decode_content=False):
                        self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except (OSError, requests.RequestException, subprocess.SubprocessError):
            self.send_error(502, "Private atlas service unavailable")

    do_GET = dispatch
    do_HEAD = dispatch
    do_POST = dispatch


class OwnerPreviewServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8776)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--release", action="store_true", help="Serve the finalized read-only website.")
    mode.add_argument('--owner-editor', action='store_true', help='Enable private label drafts on this computer.')
    parser.add_argument('--editor-dir', type=Path, help='Private owner storage directory, outside the website.')
    parser.add_argument('--open-editor', action='store_true', help='Open or reopen the owner reviewer in your browser.')
    args = parser.parse_args()
    if (args.open_editor or args.editor_dir) and not args.owner_editor:
        parser.error('--open-editor and --editor-dir require --owner-editor')
    directory = Path(__file__).resolve().parent / (".firebase-citywide/dist" if args.release else "dist")
    if args.owner_editor:
        from reviewer_http import OwnerEditor, open_launcher, reopen_if_running
        from reviewer_store import PRIVATE
        private = (args.editor_dir or PRIVATE).resolve()
    server_class = OwnerPreviewServer if args.owner_editor else ThreadingHTTPServer
    try:
        server = server_class(('127.0.0.1', args.port), partial(AtlasPreview, directory=str(directory)))
    except OSError as error:
        if error.errno in (errno.EADDRINUSE, errno.EACCES) or getattr(error, 'winerror', None) in (10013, 10048):
            if args.open_editor and reopen_if_running(private, args.port):
                raise SystemExit(0)
            parser.exit(1, f'Port {args.port} is unavailable. Reopen the running reviewer or choose another port.\n')
        raise
    with server:
        server.local_assets = True
        if args.owner_editor:
            server.editor = OwnerEditor.start(directory, private, server.server_port)
            print(f'Private label editor launcher: {private / "Open label editor.html"}', flush=True)
            if args.open_editor:
                open_launcher(private)
        print(f"Private atlas preview at http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()
