"""Fetch and verify all wide photos and footprint masks used by the annual-card reviewer."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
import threading
import time

import pandas as pd
import requests
from PIL import Image

from review_switcher_site_states import ROOT
from chicago_infill.review_image_cache import ReviewImageCache
from context_local_cloud import LocalCloud


class ReusableSession:
    def __init__(self, session):
        self.store = session.store
        self.local = threading.local()

    def request(self, method, url, **kwargs):
        if not hasattr(self.local, "client"):
            self.local.client = requests.Session()
        headers = kwargs.pop("headers", {})
        return self.store.authorized(lambda auth: self.local.client.request(method, url, headers={**headers, **auth}, **kwargs))


def run(queue, workers):
    from chicago_infill.plot_year_review import digest
    ready = json.loads((queue / "READY.json").read_bytes())
    if digest(queue / "images.parquet") != ready["images_sha256"] or digest(queue / "queue.json") != ready["queue_sha256"]:
        raise ValueError("Review roster or imagery receipts changed")
    ids = [r["plot_id"] for r in json.loads((queue / "queue.json").read_bytes())]
    images = pd.read_parquet(queue / "images.parquet")
    indexed = images.set_index(["plot_id", "year", "view"])
    if not indexed.index.is_unique:
        raise ValueError("Duplicate image receipts for a plot, year and view")
    order = pd.MultiIndex.from_product([ids, range(2010, 2026), ("wide", "wide_mask")], names=indexed.index.names)
    rows = indexed.loc[order].reset_index()
    assets = rows.drop_duplicates("sha256").to_dict("records")
    directory = ROOT / "data/site-state/v13/images/cache"
    cache = ReviewImageCache(directory, archive_limit=workers*2, download_workers=workers)
    for bucket in {r["bucket"] for r in assets}:
        cloud = LocalCloud(bucket)
        if hasattr(cloud.session, 'store'):
            cloud.session = ReusableSession(cloud.session)
        cache.clouds[bucket] = cloud
    archives = defaultdict(list)
    for row in assets:
        archives[(row["bucket"], row["object"], row["generation"])].append(row)

    def load(group):
        for row in group:
            for attempt in range(3):
                try:
                    cache.read(row)
                    break
                except (requests.RequestException, OSError) as exc:
                    if attempt == 2 or isinstance(exc, OSError) and exc.errno == 28:
                        raise
                    time.sleep(2**attempt)
        return len(group)

    done = 0
    reported = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(load, group) for group in archives.values()]
        try:
            for task in as_completed(futures):
                done += task.result()
                if time.monotonic() - reported > 15:
                    print(f"{done}/{len(assets)} unique image files ready", flush=True)
                    reported = time.monotonic()
        except BaseException:
            for task in futures:
                task.cancel()
            raise

    total = 0
    for row in assets:
        expected = row["sha256"]
        path = directory / expected[:2] / expected
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError(f"Incorrect cached file for {row['plot_id']} {row['year']}")
            stream.seek(0)
            with Image.open(stream) as image:
                image.load()
                fmt = "JPEG" if row["view"] == "wide" else "PNG"
                if image.size != (384, 384) or image.format != fmt:
                    raise ValueError(f"Unexpected cached {row['view']} format")
        total += path.stat().st_size
    report = dict(images_sha256=ready["images_sha256"], plots=len(ids), years_per_plot=16,
                  card_photos=len(rows[rows.view.eq("wide")]), card_masks=len(rows[rows.view.eq("wide_mask")]),
                  unique_files=len(assets), total_bytes=total)
    print(json.dumps(report), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", type=Path, default=ROOT / "data/interim/research/switcher_set_aside_desk_20261213")
    parser.add_argument("--workers", type=int, default=20)
    args = parser.parse_args()
    run(args.queue.resolve(), args.workers)
