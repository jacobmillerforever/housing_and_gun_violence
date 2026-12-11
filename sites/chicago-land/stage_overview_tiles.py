"""Extract small map navigation tiles from the verified annual display archive for Hosting."""
import argparse
import hashlib
import io
import json
from pathlib import Path
from urllib.parse import quote

from PIL import Image

from provision_citywide import BUCKET, session


DEST = Path(__file__).resolve().parent / "dist"
PREFIX = "releases/citywide-2010-2025-v1/"
MAX_ZOOM = 13


def materialize(year):
    base = DEST / "citywide/aerial" / str(year)
    record = json.loads((base / "coverage.json").read_bytes())
    index = json.loads((base / "index.json").read_bytes())
    tiles = []
    for z in range(record["minZoom"], MAX_ZOOM + 1):
        for y, row in index[str(z)].items():
            for x, start, length in zip(row[::3], row[1::3], row[2::3], strict=True):
                tiles.append((start, length, base / str(z) / str(int(x)) / f"{int(y)}.webp"))
    tiles.sort()
    end = 0
    for start, length, _ in tiles:
        if start != end or length < 12:
            raise ValueError("Expected contiguous overview tiles in zoom order")
        end = start + length
    if end > 16 * 1024 * 1024:
        raise ValueError("Unexpected volume for low-zoom navigation")
    archive = DEST / record["tileArchive"]
    if archive.is_file():
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != record["sha256"]:
                raise ValueError("Local display archive digest mismatch")
            stream.seek(0)
            raw = stream.read(end)
    else:
        client = session()
        url = f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/" + quote(PREFIX+record["tileArchive"],safe="")
        metadata = client.get(url, timeout=30)
        metadata.raise_for_status()
        generation = metadata.json()["generation"]
        response = client.get(url, params={"alt":"media","generation":generation},
                              headers={"Range":f"bytes=0-{end-1}"}, timeout=(20,120))
        if response.status_code != 206 or response.headers.get("Content-Range") != f"bytes 0-{end-1}/{record['bytes']}":
            raise ValueError("Server did not return the requested archive range")
        raw = response.content
    if len(raw) != end:
        raise ValueError("Incomplete navigation archive")
    for start, length, dest in tiles:
        webp = raw[start:start+length]
        with Image.open(io.BytesIO(webp)) as im:
            if im.format != "WEBP" or im.size != (record["tileSize"], record["tileSize"]):
                raise ValueError(f"Invalid tile at {dest}")
            im.verify()
        dest.parent.mkdir(parents=True, exist_ok=True)
        temp = dest.with_suffix(".tmp")
        temp.write_bytes(webp)
        temp.replace(dest)
    print(f"{year}: {len(tiles)} Hosting navigation tiles ({end:,} bytes).",flush=True)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("years",nargs="*",type=int,choices=range(2010,2026),default=[2025])
    for selected in parser.parse_args().years:
        materialize(selected)
