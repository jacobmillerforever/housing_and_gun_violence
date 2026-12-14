"""Browse the current V13 data. Earlier models require --historical."""
import argparse
import json
from pathlib import Path
import sys
from urllib.request import urlopen
import webbrowser

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CATALOG = Path("data/interim/research/plot_year_review_v1/catalog.duckdb")


def existing_viewer(url, workspace, identity):
    try:
        with urlopen(url + "/health", timeout=1) as response:
            info = json.load(response)
        return (isinstance(info, dict) and info.get("app") == "parcel-history-studio-v1"
                and info.get("release") == identity and Path(info.get("root", "")).resolve() == workspace)
    except (OSError, ValueError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=ROOT,
                        help="Research workspace containing the current release")
    parser.add_argument("--port", type=int, default=8772)
    parser.add_argument("--open", action="store_true", help="Open the viewer in the default browser")
    parser.add_argument("--example", action="store_true", help="Open the historical V12 Fillmore Street example")
    parser.add_argument("--historical", action="store_true", help="Inspect archived methods and the published V12 paper model")
    args = parser.parse_args()
    if args.example:
        example = HERE / "example/fillmore-history.html"
        print(f"Open {example}", flush=True)
        webbrowser.open(example.as_uri())
        return
    workspace = args.workspace.resolve()
    sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
    from chicago_infill.parcel_history_studio import HistoryStudio, make_studio_server
    from context_local_cloud import LocalCloud

    base = f"http://127.0.0.1:{args.port}"
    options = dict(cloud_factory=LocalCloud, export_directory=ROOT / "runs/parcel-viewer")
    if args.historical:
        if not (workspace / CATALOG).is_file():
            parser.error(f"Missing historical catalog at {workspace / CATALOG}")
        identity, suffix = "historical", "/?models=v12"
        studio = HistoryStudio(workspace, **options)
    else:
        from chicago_infill.v13_history_studio import V13Studio
        from v13_data import current_release, current_scores
        try:
            release = current_release(workspace)
            studio = V13Studio(workspace, release, current_scores(workspace, release), **options)
        except (OSError, ValueError, RuntimeError) as exc:
            parser.error(f"Cannot open the current V13 release. {exc}")
        identity, suffix = studio.identity, "/"
    try:
        if args.open and args.port and existing_viewer(base, workspace, identity):
            webbrowser.open(base + suffix)
            return
        with make_studio_server(studio, args.port) as server:
            url = f"http://127.0.0.1:{server.server_port}{suffix}"
            print(f"Parcel History Studio: {url}", flush=True)
            if args.open:
                webbrowser.open(url)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        studio.executor.shutdown(wait=True)


if __name__ == "__main__":
    main()
