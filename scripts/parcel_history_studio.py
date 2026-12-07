"""Run the read-only Parcel History Studio on http://127.0.0.1:8772."""
import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/"src"), str(ROOT/"scripts")]
from chicago_infill.parcel_history_studio import HistoryStudio, make_studio_server

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8772)
    args = parser.parse_args()
    studio = HistoryStudio(ROOT)
    server = make_studio_server(studio, args.port)
    print(f"Parcel History Studio: http://127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        studio.executor.shutdown(wait=True)
