"""Publish checksum-matched V12 inputs at Ward 27 conversion milestones."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import argparse
import hashlib
import io
import json
import zipfile

from PIL import Image
import pyarrow.parquet as pq
import shapely

from build_pilot_media import CFG, TABLES, YEAR_COLUMNS, encode, masked_input, render_chip, tile, tile_indices
from build_ward_evidence import WARD, configure_archive_reader, read


def selected_years():
    rows, timeline = read("plots.json.gz")["rows"], read("plot-years.json.gz")
    arrivals = dict(timeline["arrivals"])
    targets = defaultdict(set)
    for i, row in enumerate(rows):
        if row[6]:
            dates = [row[6]-1, row[6], arrivals.get(i)]
            for year in dates:
                if year is not None and 2010 <= year <= 2025:
                    targets[year].add(row[0])
    examples = json.loads((WARD / "overview.json").read_bytes())["examples"]
    for year in range(2010, 2026):
        targets[year].update(examples.values())
    return targets


def read_archive(records):
    from cmap_training_release import GCSZip
    from context_local_cloud import LocalCloud
    first = records[0]
    cloud = LocalCloud(first["close_bucket"])
    with GCSZip(cloud, first["close_archive_object"], first["close_generation"]) as stream, zipfile.ZipFile(stream) as archive:
        images = []
        for row in records:
            data = archive.read(row["close_member"])
            if hashlib.sha256(data).hexdigest() != row["close_image_sha256"]:
                raise ValueError("Archived public-facing crop disagrees with its release checksum.")
            with Image.open(io.BytesIO(data)) as image:
                if image.format != "JPEG" or image.size != (384, 384):
                    raise ValueError("Unexpected archived model image format.")
            directory = WARD / "models" / row["plot_id"]
            directory.mkdir(exist_ok=True, parents=True)
            (directory / f"{row['year']}.jpg").write_bytes(data)
            images.append((row["plot_id"], row["year"], len(data)))
        return images


def main(fetch_archives=False):
    targets, verified, sizes = selected_years(), defaultdict(list), []
    unavailable = defaultdict(int)
    remote = defaultdict(list)
    for year, ids in sorted(targets.items()):
        filters = [("plot_id", "in", sorted(ids))]
        records = pq.read_table(TABLES / f"annual/plots_{year}.parquet", columns=YEAR_COLUMNS, filters=filters).to_pylist()
        expected = {r["plot_id"]: r for r in
                    pq.read_table(TABLES / f"images/committed_{year}.parquet",
                                  columns=["plot_id", "year", "close_available", "close_image_sha256", "close_member",
                                           "close_bucket", "close_archive_object", "close_generation"], filters=filters).to_pylist()
                    if r["close_available"]}
        for row in records:
            pid = row["plot_id"]
            if pid not in expected or not row["geometry_wkb"]:
                unavailable["sourceUnavailable"] += 1
                continue
            indexed = expected[pid]
            existing = WARD / "models" / pid / f"{year}.jpg"
            if existing.is_file() and hashlib.sha256(existing.read_bytes()).hexdigest() == indexed["close_image_sha256"]:
                verified[pid].append(year)
                sizes.append(existing.stat().st_size)
                continue
            if hashlib.sha256(row["geometry_wkb"]).hexdigest() != row["geometry_sha256"]:
                raise ValueError("Plot geometry digest differs from source.")
            bounds = [row[k] for k in ("xmin", "ymin", "xmax", "ymax")]
            try:
                with ExitStack() as images:
                    tiles = {key: images.enter_context(tile(year, key)) for key in tile_indices(bounds, 1024)}
                    rgb, mask = render_chip(shapely.from_wkb(row["geometry_wkb"]), bounds, tiles, CFG)
                    with rgb, mask, Image.open(io.BytesIO(encode(rgb))) as decoded, masked_input(decoded, mask) as masked:
                        content = encode(masked)
            except FileNotFoundError:
                unavailable["countyTileUnavailable"] += 1
                remote[indexed["close_bucket"], indexed["close_archive_object"], indexed["close_generation"]].append(indexed)
                continue
            if hashlib.sha256(content).hexdigest() != indexed["close_image_sha256"]:
                unavailable["digestMismatch"] += 1
                continue
            directory = WARD / "models" / pid
            directory.mkdir(exist_ok=True, parents=True)
            (directory / f"{year}.jpg").write_bytes(content)
            verified[pid].append(year)
            sizes.append(len(content))
        print(f"Checked {year} model inputs.", flush=True)
    if fetch_archives:
        configure_archive_reader()
        with ThreadPoolExecutor(max_workers=5) as pool:
            for i, rows in enumerate(pool.map(read_archive, remote.values()), 1):
                for pid, year, size in rows:
                    verified[pid].append(year)
                    sizes.append(size)
                    unavailable["countyTileUnavailable"] -= 1
                if i % 15 == 0:
                    print(f"Verified archived inputs from {i}/{len(remote)} ZIP files.", flush=True)
    for years in verified.values():
        years.sort()
    result = {"plots": verified, "requested": sum(map(len, targets.values())), "verified":len(sizes),
              "bytes":sum(sizes), "unavailable":unavailable,
              "scope":"Year before first construction, first construction and first housing for conversions, "
                      "plus all years for the four featured plots. Each JPEG matches the V12 input checksum."}
    (WARD / "model-index.json").write_text(json.dumps(result, separators=(",", ":")), encoding="utf8")
    print(json.dumps({k:v for k,v in result.items() if k not in ("plots", "scope")}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch-archives", action="store_true", help="Read missing JPEG members from the project's private study archives.")
    main(parser.parse_args().fetch_archives)
