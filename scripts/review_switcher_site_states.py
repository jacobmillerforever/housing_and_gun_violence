"""Open the original Plot Year Desk annual cards for the switcher set-asides."""
import argparse
import json
from http.server import ThreadingHTTPServer
from pathlib import Path
import secrets
import sqlite3
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
# The already deployed local session launcher looks this key up before make_server.
# Keep its startup interface while always serving assets from this checkout.
LEGACY = ROOT
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
from chicago_infill.plot_year_review import LocalReviewHandler, ReviewCatalog
from chicago_infill.switcher_site_state import open_section


def make_server(section, port, *, token=None):
    token = token or secrets.token_urlsafe(32)
    shared_assets = {"/style.css": "text/css", "/commercial-evidence.js": "text/javascript"}
    switcher_assets = ROOT / "src/chicago_infill/switcher_web"
    section.assets = switcher_assets

    class Handler(LocalReviewHandler):
        def do_GET(self):
            if not self.local_request():
                return self.send(403, {"error": "Local access only"})
            url = urlsplit(self.path)
            try:
                if url.path == "/site-state.js":
                    return self.send(200, (switcher_assets / "site-state.js").read_bytes(), "text/javascript; charset=utf-8")
                if url.path == "/site-state.css":
                    css = (section.assets / "site-state.css").read_bytes() + b"\n" + (switcher_assets / "annual-cards.css").read_bytes()
                    return self.send(200, css, "text/css; charset=utf-8")
                if url.path in shared_assets:
                    return self.send(200, (section.assets / url.path[1:]).read_bytes(), shared_assets[url.path])
                return section.get(self, url, token)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                return
            except (KeyError, ValueError) as error:
                return self.send(400, {"error": str(error)})
            except (OSError, sqlite3.Error):
                return self.send(500, {"error": "Could not read the saved review evidence."})

        def do_POST(self):
            if not self.local_request() or self.headers.get("X-Review-Token") != token:
                return self.send(403, {"error": "Invalid local session"})
            return section.post(self)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8779)
    parser.add_argument("--queue", type=Path, default=ROOT / "data/interim/research/switcher_set_aside_desk_20261213")
    parser.add_argument("--output", type=Path, default=ROOT / "data/annotations/switcher_set_aside_annual_cards_v1")
    args = parser.parse_args()
    catalog = ReviewCatalog(ROOT / "data/interim/research/plot_year_review_v1/catalog.duckdb", use_bundle=False)
    section = open_section(catalog, args.queue.resolve(), args.output.resolve())
    with make_server(section, args.port) as server:
        print(json.dumps(dict(url=f"http://127.0.0.1:{server.server_port}/site-state", plots=len(section.store.ids),
                              database=str(section.store.db_path))), flush=True)
        server.serve_forever()
