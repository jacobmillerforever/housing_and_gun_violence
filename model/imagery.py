"""Restore annual model crops to a local SQLite image store. Run from the repo root."""
import argparse
from collections import OrderedDict
from contextlib import ExitStack, closing
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import zipfile
import zlib

import numpy as np
import pandas as pd
from PIL import Image
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]
from cmap_training_image_worker import products
from cmap_training_release import GCSZip
from context_cloud_common import Cloud, RemoteZip, request
from chicago_infill.parcel_images import IMAGERY, tile_indices


VIEWS = ("close", "wide")
FIELDS = ("close_image", "close_mask", "wide_image", "wide_mask")


def digest(content):
    return hashlib.sha256(content).hexdigest()


def match_mask_encoding(payload, expected):
    """Pillow wheels use zlib or zlib-ng. Try standard zlib's original PNG stream."""
    if digest(payload) == expected:
        return payload
    pos = 8
    chunks, compressed = [], []
    while pos < len(payload):
        size = int.from_bytes(payload[pos:pos+4], "big")
        chunk = payload[pos:pos+12+size]
        if chunk[4:8] == b"IDAT":
            compressed.append(chunk[8:-4])
            if len(compressed) == 1:
                chunks.append(None)
        else:
            chunks.append(chunk)
        pos += size + 12
    raw = zlib.decompress(b"".join(compressed))
    encoder = zlib.compressobj(strategy=zlib.Z_FILTERED)
    content = b"IDAT" + encoder.compress(raw) + encoder.flush()
    encoded = (len(content)-4).to_bytes(4, "big") + content + zlib.crc32(content).to_bytes(4, "big")
    return payload[:8] + b"".join(encoded if part is None else part for part in chunks)


class ArchivePool:
    def __init__(self):
        self.open = OrderedDict()

    def read(self, key, opener, member):
        if key not in self.open:
            with ExitStack() as stack:
                stream = stack.enter_context(opener())
                archive = stack.enter_context(zipfile.ZipFile(stream))
                self.open[key] = (archive, stack.pop_all())
            if len(self.open) > 8:
                self.open.popitem(last=False)[1][1].close()
        self.open.move_to_end(key)
        return self.open[key][0].read(member)

    def close(self):
        for _, stack in self.open.values():
            stack.close()


def year_table(release, folder, year, plots):
    filters = [("plot_id", "in", plots)] if plots else None
    path = release / folder / f"year_{year}.parquet"
    if not path.is_file():
        source = {"images": f"images/committed_{year}.parquet", "geometry": f"annual/plots_{year}.parquet"}
        path = release / source[folder]
    table = pd.read_parquet(path, filters=filters)
    if table.empty or not table.year.eq(year).all() or table.plot_id.duplicated().any():
        raise ValueError(f"Expected unique nonempty {folder} records for {year}")
    if plots and set(table.plot_id) != set(plots):
        raise ValueError(f"Some requested plot IDs are absent from {folder} for {year}")
    return table


def drive_session(auth):
    from google.auth.transport.requests import AuthorizedSession
    if auth == "windows":
        from chicago_infill.local_drive import credentials_from_store
        credentials = credentials_from_store()
    else:
        import google.auth
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/drive.readonly"])
    return AuthorizedSession(credentials)


def county_tile(session, year, x, y):
    params = dict(f="image", bbox=f"{x*1024},{y*1024},{(x+1)*1024},{(y+1)*1024}",
                  bboxSR=3435, imageSR=3435, size="2048,2048", format="jpg", compressionQuality=95,
                  bandIds="0,1,2", interpolation="RSP_BilinearInterpolation", adjustAspectRatio="false")
    url = f"{IMAGERY}/CookOrtho{year}/ImageServer/exportImage"
    with request(session, "GET", url, params=params) as response:
        response.raise_for_status()
        if "json" in response.headers.get("Content-Type", "").lower():
            error = response.json().get("error", {})
            raise ValueError(f"CookOrtho{year} did not return imagery for tile {x}_{y}: "
                             f"{error.get('message', 'inspect the county service for this year')}")
        return response.content


class TileSource:
    def __init__(self, args, pool, stack):
        self.args, self.pool = args, pool
        self.session = stack.enter_context(requests.Session())
        self.drive = stack.enter_context(drive_session(args.drive_auth)) if args.source == "drive" else None
        self.index = {}
        if args.drive_index:
            frame = pd.read_parquet(args.drive_index)
            if not frame.key.is_unique:
                raise ValueError("Repeated source tile key in the Drive index")
            self.index = frame.set_index("key").to_dict("index")
        self.checked = set()

    def tile(self, year, x, y):
        key = f"{year}/{x}_{y}.jpg"
        path = (self.args.tile_root or (self.args.output / "tiles")) / key
        if key in self.checked:
            return path
        ref = self.index.get(key)
        if path.exists():
            payload = path.read_bytes()
        elif self.args.source == "tiles":
            raise FileNotFoundError(f"Required cached tile {path}")
        elif self.drive and ref:
            payload = self.pool.read(ref["drive_id"],
                lambda: RemoteZip(self.drive, ref["drive_id"], ref["archive_bytes"]), ref["member"])
        elif self.drive and not self.args.county_fallback:
            raise ValueError(f"Tile {key} is absent from the Drive index. Use --county-fallback to fetch gaps.")
        else:
            payload = county_tile(self.session, year, x, y)
        if ref and digest(payload) != ref["sha256"]:
            raise ValueError(f"Source tile checksum differs from the archive for {key}")
        with Image.open(io.BytesIO(payload)) as tile:
            if tile.size != (2048,2048) or tile.mode != "RGB" or np.asarray(tile).std() < 2:
                raise ValueError(f"Unusable Cook County RGB tile {key}")
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            from tempfile import NamedTemporaryFile
            with NamedTemporaryFile(dir=path.parent, delete=False) as staged:
                staged.write(payload)
            Path(staged.name).replace(path)
        self.checked.add(key)
        return path

    def read(self, row):
        bounds = []
        if row.need_close:
            bounds.append((row.xmin, row.ymin, row.xmax, row.ymax))
        if row.need_wide:
            bounds.append((row.wide_left, row.wide_bottom, row.wide_left+row.wide_side, row.wide_bottom+row.wide_side))
        coords = {key for extent in bounds for key in tile_indices(extent, 1024)}
        return {key: self.tile(row.year, *key) for key in sorted(coords)}


class GcsCrops:
    def __init__(self, mirror, pool, stack):
        self.clients, self.pool, self.stack = {}, pool, stack
        self.mirror = mirror.removeprefix("gs://").strip("/").partition("/") if mirror else None

    def read(self, row, view, field):
        bucket = row[view + "_bucket"]
        name = row[view + "_archive_object"]
        if self.mirror:
            bucket, _, prefix = self.mirror
            name = "/".join(filter(None, (prefix, name)))
        if bucket not in self.clients:
            self.clients[bucket] = Cloud(bucket)
            self.stack.callback(self.clients[bucket].session.close)
        client = self.clients[bucket]
        def open_zip():
            generation = client.metadata(name)["generation"] if self.mirror else row[view + "_generation"]
            return GCSZip(client, name, generation)
        member = row[view + ("_mask_member" if field.endswith("_mask") else "_member")]
        return self.pool.read((bucket, name, str(row[view + "_generation"])), open_zip, member)


def load_rows(args, year):
    if args.new_vintage:
        geometry = year_table(args.release, "geometry", year, args.plot)
        if (args.release / "images" / f"year_{year}.parquet").exists():
            raise ValueError("An image index already exists for this year. Use it to verify the images.")
        return geometry
    images = year_table(args.release, "images", year, args.plot)
    if args.source == "gcs":
        return images
    geometry = year_table(args.release, "geometry", year, args.plot)
    keys = ["plot_id", "year", "image_id", "geometry_sha256"]
    joined = images.merge(geometry, on=keys, validate="one_to_one", suffixes=("", "_geometry"))
    if len(images) != len(geometry) or len(joined) != len(images):
        raise ValueError("Image and geometry populations or footprint identities differ")
    return joined


def restore_year(args, year, source):
    rows = load_rows(args, year)
    config = json.loads((ROOT / "config/parcel_image_dataset.json").read_text())
    args.output.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.output / f"year_{year}.sqlite3")) as db:
        db.executescript("""
          CREATE TABLE IF NOT EXISTS blobs (sha256 TEXT PRIMARY KEY, content BLOB NOT NULL);
          CREATE TABLE IF NOT EXISTS plots (plot_id TEXT PRIMARY KEY, geometry_sha256 TEXT,
            close_image TEXT, close_mask TEXT, wide_image TEXT, wide_mask TEXT);
        """)
        for record in rows.itertuples(index=False):
            row = record._asdict()
            geom = row["geometry_sha256"] if pd.notna(row["geometry_sha256"]) else None
            desired = {}
            for view in VIEWS:
                available = geom is not None if args.new_vintage else row[view + "_available"]
                for kind in ("image", "mask"):
                    key = view + "_" + kind
                    if available and (args.new_vintage or pd.notna(row[key + "_sha256"])):
                        desired[key] = None if args.new_vintage else row[key + "_sha256"]
                    elif available and kind == "image":
                        raise ValueError(f"Missing expected {key} checksum for {row['plot_id']}")
            existing = db.execute("SELECT geometry_sha256,close_image,close_mask,wide_image,wide_mask FROM plots WHERE plot_id=?",
                                  (row["plot_id"],)).fetchone()
            if existing:
                if existing[0] != geom or any((key in desired) != (value is not None) or
                    (desired.get(key) is not None and desired[key] != value) for key, value in zip(FIELDS, existing[1:])):
                    raise ValueError("Existing plot differs from inputs. Use a new release output.")
                continue
            if args.source == "gcs":
                raw = {k: source.read(row, k.split("_")[0], k) for k in desired}
            elif desired:
                if not geom or digest(row["geometry_wkb"]) != geom:
                    raise ValueError(f"Geometry checksum differs for {row['plot_id']}")
                crop = SimpleNamespace(**row, need_close="close_image" in desired, need_wide="wide_image" in desired)
                rendered = products(crop, source.read(crop), config)
                raw = {k: rendered[k.removesuffix("_image")] for k in desired}
            else:
                raw = {}
            hashes = {}
            with db:
                for key, payload in raw.items():
                    expected = desired[key]
                    if expected and key.endswith("_mask") and args.source != "gcs":
                        payload = match_mask_encoding(payload, expected)
                    checksum = digest(payload)
                    if expected and checksum != expected:
                        raise ValueError(f"{row['plot_id']} {year} {key} differs from archived SHA-256")
                    hashes[key] = checksum
                    db.execute("INSERT OR IGNORE INTO blobs VALUES (?,?)", (checksum, payload))
                db.execute("INSERT INTO plots VALUES (?,?,?,?,?,?)",
                           (row["plot_id"], geom, *(hashes.get(k) for k in FIELDS)))
    print(f"{year}: {len(rows):,} plot records in {args.output / f'year_{year}.sqlite3'}")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", choices=["gcs", "drive", "county", "tiles"], required=True)
    p.add_argument("--release", type=Path, required=True, help="Directory containing images/ and/or geometry/ year partitions")
    p.add_argument("--year", type=int, nargs="+", required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--plot", nargs="+", help="Restore just the listed plot IDs")
    p.add_argument("--drive-index", type=Path, help="Original source_tiles.parquet")
    p.add_argument("--drive-auth", choices=["adc", "windows"], default="adc")
    p.add_argument("--county-fallback", action="store_true", help="Fetch Drive index gaps from the county")
    p.add_argument("--tile-root", type=Path, help="Tiles laid out as YEAR/X_Y.jpg")
    p.add_argument("--gcs-mirror", help="gs://bucket/optional-prefix containing the original crop archive object paths")
    p.add_argument("--new-vintage", action="store_true", help="Derive a new image index from a new year's geometry")
    args = p.parse_args()
    if args.source == "drive" and not args.drive_index:
        p.error("--source drive requires --drive-index")
    if args.source == "tiles" and not args.tile_root:
        p.error("--source tiles requires --tile-root")
    if args.new_vintage and (args.source == "gcs" or any(y <= 2025 for y in args.year)):
        p.error("--new-vintage requires a post-2025 year and a tile source")
    if args.gcs_mirror and (args.source != "gcs" or not args.gcs_mirror.startswith("gs://")):
        p.error("--gcs-mirror requires --source gcs and a gs:// URI")
    with ExitStack() as stack:
        pool = stack.enter_context(closing(ArchivePool()))
        source = GcsCrops(args.gcs_mirror, pool, stack) if args.source == "gcs" else TileSource(args, pool, stack)
        for year in args.year:
            restore_year(args, year, source)


if __name__ == "__main__":
    main()
