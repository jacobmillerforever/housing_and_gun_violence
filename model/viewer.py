"""Browse parcel histories locally, or open the bundled 16-year example."""
import argparse
import json
from pathlib import Path
import sys
from urllib.request import urlopen
import webbrowser

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CATALOG = Path("data/interim/research/plot_year_review_v1/catalog.duckdb")


def existing_viewer(url, workspace):
    try:
        with urlopen(url + "/health", timeout=1) as response:
            info = json.load(response)
        return (isinstance(info, dict) and info.get("app") == "parcel-history-studio-v1"
                and Path(info.get("root", "")).resolve() == workspace)
    except (OSError, ValueError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=ROOT,
                        help="Research workspace containing the prepared plot review catalog and imagery indexes")
    parser.add_argument("--port", type=int, default=8772)
    parser.add_argument("--open", action="store_true", help="Open the viewer in the default browser")
    parser.add_argument("--example", action="store_true", help="Open the offline Fillmore Street history")
    args = parser.parse_args()
    if args.example:
        example = HERE / "example/fillmore-history.html"
        print(f"Open {example}", flush=True)
        webbrowser.open(example.as_uri())
        return
    workspace = args.workspace.resolve()
    catalog = workspace / CATALOG
    if not catalog.is_file():
        parser.error(f"Missing {catalog}. Pass --workspace with the prepared catalog, or --example for the bundled history.")

    sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
    from chicago_infill.parcel_history_studio import HistoryStudio, make_studio_server
    from context_cloud_common import Cloud

    base = f"http://127.0.0.1:{args.port}"
    if args.open and args.port and existing_viewer(base, workspace):
        webbrowser.open(base + "/?models=v12")
        return
    studio = HistoryStudio(workspace, cloud_factory=Cloud, export_directory=ROOT / "runs/parcel-viewer")
    try:
        with make_studio_server(studio, args.port) as server:
            url = f"http://127.0.0.1:{server.server_port}/?models=v12"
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
