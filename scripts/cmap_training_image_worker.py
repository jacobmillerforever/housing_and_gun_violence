"""Create missing close/wide crops from verified cached or public source tiles.

Portable CPU-only worker. Publishes resumable, immutable per-batch receipts.
No training, prediction, raw administrative uploads, or cloud VM creation.
"""
from concurrent.futures import ThreadPoolExecutor
from collections import OrderedDict
from datetime import datetime, timezone
from functools import lru_cache
import argparse
import hashlib
import io
import json
import math
import os
from pathlib import Path
import shutil
import threading
import time
import zipfile

import numpy as np
import pandas as pd
import requests
import shapely
from PIL import Image, ImageDraw

from context_cloud_common import Cloud, RemoteZip, grouped_zip_members, atomic_json, request, sha
from chicago_infill.parcel_images import IMAGERY, MAX_MOSAIC_PIXELS, render_chip, tile_indices, masked_input


def digest(payload): return hashlib.sha256(payload).hexdigest()


class UnavailableTile(ValueError):
    """The provider returned a decoded tile with no usable source pixels."""
    pass


def encode(image, format="JPEG"):
    stream = io.BytesIO()
    image.save(stream, format=format, **({"quality": 92} if format == "JPEG" else {}))
    return stream.getvalue()


def write_member(archive, name, payload):
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_STORED
    archive.writestr(info, payload)


@lru_cache(maxsize=96)
def decoded_tile(path):
    # Source tiles are hash-verified and immutable within a run. Readers borrow
    # fully decoded pixels; eviction drops a reference without closing an image
    # another render thread is using, matching the existing wide-image worker.
    with Image.open(path) as image:
        image.load()
        return image.copy()


def wide_crop(geometry, bounds, tile_paths, pixels=384):
    """Match the prior bilinear wide recipe with bounded native strip memory."""
    left, bottom, right, top = bounds
    width = round((right-left)*2); height = round((top-bottom)*2)
    strip_height = max(1, min(height, MAX_MOSAIC_PIXELS//max(width, 1)))
    intermediate = Image.new("RGB", (pixels, height))
    try:
        for start in range(0, height, strip_height):
            h = min(strip_height, height-start)
            strip = Image.new("RGB", (width, h))
            try:
                for tx, ty in tile_indices(bounds, 1024):
                    y = round((top-(ty+1)*1024)*2)
                    if y >= start+h or y+2048 <= start: continue
                    tile = decoded_tile(str(tile_paths[(tx, ty)]))
                    strip.paste(tile, (round((tx*1024-left)*2), y-start))
                reduced = strip.resize((pixels, h), Image.Resampling.BILINEAR)
                intermediate.paste(reduced, (0, start)); reduced.close()
            finally: strip.close()
        rgb = intermediate.resize((pixels, pixels), Image.Resampling.BILINEAR)
    finally: intermediate.close()
    mask = Image.new("L", (pixels, pixels)); draw = ImageDraw.Draw(mask)
    def points(ring): return [((x-left)/(right-left)*pixels, (top-y)/(top-bottom)*pixels) for x,y,*_ in ring.coords]
    for polygon in shapely.get_parts(geometry):
        if polygon.geom_type != "Polygon": continue
        draw.polygon(points(polygon.exterior), fill=255)
        for ring in polygon.interiors: draw.polygon(points(ring), fill=0)
    return rgb, mask


class Tiles:
    def __init__(self, work, sources, cloud, prefix, deadline, cache_gb):
        self.root = work / "tiles"; self.root.mkdir(parents=True, exist_ok=True)
        self.sources = sources.set_index("key").to_dict("index")
        self.cloud = cloud; self.prefix = prefix; self.deadline = deadline
        self.local = threading.local(); self.cache_bytes = cache_gb*1024**3
        self.counts = {"drive_cache": 0, "provider": 0, "cloud_cache": 0, "local_cache": 0}
        self.counter_lock = threading.Lock()
        self.transfer = dict(drive_bytes=0, drive_range_requests=0, drive_archives=0)

    def bump(self, source):
        with self.counter_lock: self.counts[source] += 1

    def cached(self, key):
        if time.time() >= self.deadline-300: raise TimeoutError("Data preparation deadline reached")
        path = self.root / key; receipt_path = path.with_suffix(".json")
        if path.with_suffix('.unavailable.json').exists():
            raise UnavailableTile('blank_source_tile:'+key)
        if receipt_path.exists() and path.exists():
            receipt = json.loads(receipt_path.read_text())
            if sha(path) == receipt["sha256"]:
                os.utime(path, None); self.bump("local_cache"); return key, path, receipt["sha256"]
        return None

    def drive_session(self):
        if not hasattr(self.local, "drive"):
            from google.auth.transport.requests import AuthorizedSession
            if os.name == "nt":
                from chicago_infill.local_drive import credentials_from_store
                credentials = credentials_from_store()
            else:
                import google.auth
                credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/drive.readonly"])
            self.local.drive = AuthorizedSession(credentials)
        return self.local.drive

    def fetch_group(self, keys):
        """One archive reader per group; bounded coalescing and checksum checks."""
        remaining = {}; results = []
        for key in keys:
            try: cached = self.cached(key)
            except UnavailableTile:
                results.append((key, None, None)); continue
            if cached is not None: results.append(cached)
            else: remaining[self.sources[key]['member']] = key
        if not remaining: return results
        first = self.sources[next(iter(remaining.values()))]
        remote = RemoteZip(self.drive_session(), first['drive_id'], first['archive_bytes'])
        try:
            # Prime the ZIP footer in one range. This also keeps HTTP failures
            # outside zipfile's EOF probe, which otherwise masks OSError subclasses.
            remote.seek(max(0,remote.size-65536)); remote.read(min(remote.size,65536))
            with zipfile.ZipFile(remote) as archive:
                for member, payload in grouped_zip_members(archive, remote, remaining, maximum_span=16*1024**2):
                    if time.time() >= self.deadline-300: raise TimeoutError("Data preparation deadline reached")
                    key = remaining[member]
                    if digest(payload) != self.sources[key]['sha256']:
                        raise ValueError('Saved source tile checksum mismatch: '+key)
                    try: results.append(self.save(key, payload, 'drive_cache'))
                    except UnavailableTile: results.append((key, None, None))
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code not in [401,403,404]: raise
            finished = {r[0] for r in results}
            for key in remaining.values():
                if key not in finished:
                    try: results.append(self.fetch(key, skip_drive=True))
                    except UnavailableTile: results.append((key, None, None))
        finally:
            with self.counter_lock:
                self.transfer['drive_bytes'] += remote.bytes_read
                self.transfer['drive_range_requests'] += remote.range_requests
                self.transfer['drive_archives'] += 1
            remote.cache.clear(); remote.close()
        return results

    def fetch_many(self, keys, executor):
        """Group a bounded lookahead window without changing crop batch identity."""
        groups = {}; other = []; results = []
        for key in sorted(set(keys)):
            try: cached = self.cached(key)
            except UnavailableTile:
                results.append((key, None, None)); continue
            if cached is not None: results.append(cached)
            elif key in self.sources: groups.setdefault(self.sources[key]['drive_id'], []).append(key)
            else: other.append(key)
        def available(key):
            try: return self.fetch(key)
            except UnavailableTile: return key, None, None
        # Submit both archive and provider work immediately to avoid an idle pool.
        futures = [executor.submit(self.fetch_group, group) for group in groups.values()]
        singles = [executor.submit(available, key) for key in other]
        for future in futures: results.extend(future.result())
        results.extend(future.result() for future in singles)
        assert len(results) == len(set(keys))
        return results

    def fetch(self, key, skip_drive=False):
        cached = self.cached(key)
        if cached is not None: return cached
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        source = self.sources.get(key); payload = None; kind = None
        if source and not skip_drive:
            if not hasattr(self.local, "drive"):
                try:
                    from google.auth.transport.requests import AuthorizedSession
                    if os.name == "nt":
                        from chicago_infill.local_drive import credentials_from_store
                        credentials = credentials_from_store()
                    else:
                        import google.auth
                        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/drive.readonly"])
                    self.local.drive = AuthorizedSession(credentials)
                except Exception:
                    self.local.drive = None
            if self.local.drive is not None:
                try:
                    if not hasattr(self.local,'archives'): self.local.archives=OrderedDict()
                    key_archive=source['drive_id']
                    if key_archive not in self.local.archives:
                        remote=RemoteZip(self.local.drive,key_archive,source['archive_bytes'])
                        self.local.archives[key_archive]=(remote,zipfile.ZipFile(remote))
                        if len(self.local.archives)>4:
                            _,(old_remote,old_archive)=self.local.archives.popitem(last=False)
                            old_archive.close();old_remote.close()
                    self.local.archives.move_to_end(key_archive)
                    payload=self.local.archives[key_archive][1].read(source['member'])
                    if digest(payload) != source["sha256"]: raise ValueError("Saved source tile checksum mismatch")
                    kind = "drive_cache"
                except requests.HTTPError as exc:
                    if exc.response is None or exc.response.status_code not in [401,403,404]: raise
                    payload = None
        cloud_name = self.prefix + "/source_tiles/" + key
        if payload is None:
            saved = self.cloud.get_json(cloud_name + ".json")
            if saved:
                self.cloud.download(cloud_name, path, saved["sha256"])
                payload = path.read_bytes(); kind = "cloud_cache"
        request_info = None
        if payload is None:
            unavailable=self.cloud.get_json(self.prefix+'/source_coverage/'+key+'.json')
            if unavailable:
                atomic_json(path.with_suffix('.unavailable.json'),unavailable)
                raise UnavailableTile('blank_source_tile:'+key)
            year, filename = key.split("/"); tx, ty = map(int, filename.removesuffix(".jpg").split("_"))
            params = {"f": "image", "bbox": f"{tx*1024},{ty*1024},{(tx+1)*1024},{(ty+1)*1024}",
                "bboxSR": 3435, "imageSR": 3435, "size": "2048,2048", "format": "jpg", "compressionQuality": 95,
                "bandIds": "0,1,2", "interpolation": "RSP_BilinearInterpolation", "adjustAspectRatio": "false"}
            url = f"{IMAGERY}/CookOrtho{year}/ImageServer/exportImage"
            with requests.Session() as session:
                response = request(session, "GET", url, params=params)
                response.raise_for_status(); payload = response.content; response.close()
            kind = "provider"; request_info = dict(url=url, parameters=params)
        return self.save(key, payload, kind, request_info)

    def save(self, key, payload, kind, request_info=None):
        path = self.root / key; path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path = path.with_suffix('.json')
        cloud_name = self.prefix + '/source_tiles/' + key
        with Image.open(io.BytesIO(payload)) as image:
            image.load()
            if image.size != (2048,2048) or image.mode != "RGB":
                raise ValueError("Source tile has unexpected dimensions or mode: " + key)
            if np.asarray(image).std() < 2:
                # Preserve exact evidence; do not turn transport failures into
                # missing imagery or silently substitute another image year.
                missing = dict(key=key, status='blank_source_tile', sha256=digest(payload),
                    bytes=len(payload), source=kind, request=request_info,
                    utc=datetime.now(timezone.utc).isoformat())
                atomic_json(path.with_suffix('.unavailable.json'), missing)
                self.cloud.upload(path.with_suffix('.unavailable.json'), self.prefix+'/source_coverage/'+key+'.json')
                raise UnavailableTile('blank_source_tile:'+key)
        checksum = digest(payload)
        temporary = path.with_suffix(".partial"); temporary.write_bytes(payload); temporary.replace(path)
        receipt = dict(key=key, sha256=checksum, source=kind, bytes=len(payload),
            source_request=request_info, utc=datetime.now(timezone.utc).isoformat())
        atomic_json(receipt_path, receipt)
        if kind == "provider":
            # Preserve newly acquired original pixels before evicting scratch.
            self.cloud.upload(path, cloud_name); self.cloud.upload(receipt_path, cloud_name + ".json")
        self.bump(kind)
        return key, path, checksum

    def prune(self):
        files = sorted(self.root.glob("*/*.jpg"), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        for path in files:
            if total <= self.cache_bytes: break
            assert path.resolve().is_relative_to(self.root.resolve())
            total -= path.stat().st_size; path.unlink()
            receipt = path.with_suffix(".json")
            if receipt.exists(): receipt.unlink()


def products(row, tile_paths, image_config):
    geometry = shapely.from_wkb(row.geometry_wkb)
    result = {}
    if row.need_close:
        bounds = (row.xmin, row.ymin, row.xmax, row.ymax)
        def loader(key):
            # The large-footprint strip renderer owns and closes loader results.
            return decoded_tile(str(tile_paths[key])).copy()
        native = round((row.xmax-row.xmin)*2)*round((row.ymax-row.ymin)*2)
        tiles = {} if native > MAX_MOSAIC_PIXELS else {
            k: decoded_tile(str(tile_paths[k])) for k in tile_indices(bounds, 1024)}
        rgb, mask = render_chip(geometry, bounds, tiles, image_config, tile_loader=loader)
        raw = encode(rgb)
        with Image.open(io.BytesIO(raw)) as decoded:
            masked = masked_input(decoded, mask); result["close"] = encode(masked); masked.close()
        result["close_rgb"] = raw; result["close_mask"] = encode(mask, "PNG")
        rgb.close(); mask.close()
    if row.need_wide:
        bounds = (row.wide_left, row.wide_bottom, row.wide_left+row.wide_side, row.wide_bottom+row.wide_side)
        rgb, mask = wide_crop(geometry, bounds, tile_paths)
        result["wide"] = encode(rgb); result["wide_mask"] = encode(mask, "PNG")
        rgb.close(); mask.close()
    return result


def tile_keys(frame, year):
    needed = set()
    for row in frame.itertuples():
        if row.need_close: needed.update(tile_indices((row.xmin,row.ymin,row.xmax,row.ymax),1024))
        if row.need_wide: needed.update(tile_indices((row.wide_left,row.wide_bottom,row.wide_left+row.wide_side,row.wide_bottom+row.wide_side),1024))
    return {f'{year}/{x}_{y}.jpg' for x,y in needed}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, required=True); parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--years", type=int, nargs="+"); parser.add_argument("--max-shards", type=int)
    parser.add_argument("--deadline", type=float, required=True); parser.add_argument("--cache-gb", type=float, default=1)
    parser.add_argument('--prefetch-batches', type=int, default=16)
    parser.add_argument('--fetch-threads', type=int, default=8)
    parser.add_argument('--run-id', default='original')
    args = parser.parse_args(); data = args.data; work = args.work; work.mkdir(parents=True, exist_ok=True)
    config = json.loads((data / "config.json").read_text()); prefix = config["version"]
    image_config = json.loads((data / "image_config.json").read_text())
    if os.name == "nt":
        from context_local_cloud import LocalCloud
        cloud = LocalCloud(config["output_bucket"])
    else: cloud = Cloud(config["output_bucket"])
    tile_store = Tiles(work, pd.read_parquet(data / "source_tiles.parquet"), cloud, prefix, args.deadline, args.cache_gb)
    committed = 0; complete_years = []; started = time.monotonic(); committed_rows = 0; resumed_rows = 0
    timings = dict(fetch_seconds=0., render_seconds=0., verify_seconds=0., publish_seconds=0.)
    def progress(**value):
        value.update(utc=datetime.now(timezone.utc).isoformat(), source_tile_counts=tile_store.counts)
        value.update(elapsed_seconds=time.monotonic()-started,committed_rows=committed_rows,render_threads=4)
        value.update(transfer=tile_store.transfer, timings=timings, fetch_threads=args.fetch_threads,
            prefetch_batches=args.prefetch_batches,run_id=args.run_id,resumed_rows=resumed_rows)
        atomic_json(work / "progress.json", value)
        cloud.upload(work / "progress.json", prefix + "/imagery/progress.json", mutable=True)
        print(json.dumps(value), flush=True)
    assert 1 <= args.prefetch_batches <= 32 and 1 <= args.fetch_threads <= 8
    with ThreadPoolExecutor(max_workers=args.fetch_threads) as fetcher, ThreadPoolExecutor(max_workers=4) as renderer:
        for year in args.years or config["image_years"]:
            frame = pd.read_parquet(data / f"work_{year}.parquet")
            annual_prior = cloud.get_json(f'{prefix}/imagery/{year}/READY.json')
            if annual_prior:
                assert annual_prior['complete'] and annual_prior['rows'] == len(frame)
                assert annual_prior['work_sha256'] == sha(data / f'work_{year}.parquet')
                resumed_rows += len(frame)
                complete_years.append(annual_prior); progress(stage='year_reused', year=year, rows=len(frame)); continue
            parts = []; done = 0
            batches = list(frame.groupby('crop_batch', sort=True))
            def previous_batch(pair):
                batch, part = pair
                previous = cloud.get_json(f'{prefix}/imagery/{year}/{batch}.zip.json')
                if previous:
                    assert previous['object'] == f'{prefix}/imagery/{year}/{batch}.zip'
                    assert previous['rows'] == len(part) and previous['year'] == year
                    identity = digest(part[["image_id", "geometry_sha256", "need_close", "need_wide"]].to_json(orient="records").encode())
                    assert previous['identity_sha256'] == identity
                    metadata = cloud.metadata(previous['object'])
                    assert metadata and int(metadata['size']) == previous['bytes']
                return batch, previous
            previous_by_batch = dict(fetcher.map(previous_batch, batches))
            pending = [(b,p) for b,p in batches if not previous_by_batch[b]]
            pending_positions = {b:i for i,(b,p) in enumerate(pending)}
            window_batches = set(); window_tiles = {}
            for batch, part in batches:
                if time.time() >= args.deadline-300: raise TimeoutError("Data preparation deadline reached")
                if (work / "STOP").exists(): raise RuntimeError("User stop requested")
                if shutil.disk_usage(work).free < 3*1024**3: raise RuntimeError("Crop scratch free-space reserve reached")
                identity = digest(part[["image_id", "geometry_sha256", "need_close", "need_wide"]].to_json(orient="records").encode())
                object_name = f"{prefix}/imagery/{year}/{batch}.zip"
                previous = previous_by_batch[batch]
                if previous:
                    parts.append(previous); done += len(part); resumed_rows += len(part); continue
                if batch not in window_batches:
                    tile_store.prune()
                    start = pending_positions[batch]
                    window = pending[start:start+args.prefetch_batches]
                    keys = set().union(*(tile_keys(p,year) for b,p in window))
                    progress(stage='fetching_source_window',year=year,first_batch=batch,
                        batches=len(window),tiles=len(keys))
                    before = time.monotonic()
                    fetched_window = tile_store.fetch_many(keys, fetcher)
                    timings['fetch_seconds'] += time.monotonic()-before
                    window_tiles = {r[0]:r for r in fetched_window}
                    window_batches = {b for b,p in window}
                    progress(stage='source_window_ready',year=year,first_batch=batch,
                        batches=len(window),tiles=len(keys))
                fetched = [window_tiles[k] for k in sorted(tile_keys(part,year))]
                paths = {tuple(map(int,k.split('/')[1].removesuffix('.jpg').split('_'))): p for k,p,h in fetched if p is not None}
                tile_hashes = {k:h for k,p,h in fetched}
                target = work / (batch + ".zip"); index = []
                before = time.monotonic()
                def render_row(row):
                    close_ok = row.need_close and all(k in paths for k in tile_indices((row.xmin,row.ymin,row.xmax,row.ymax),1024))
                    wide_ok = row.need_wide and all(k in paths for k in tile_indices((row.wide_left,row.wide_bottom,row.wide_left+row.wide_side,row.wide_bottom+row.wide_side),1024))
                    return row,close_ok,wide_ok,products(row._replace(need_close=close_ok,need_wide=wide_ok),paths,image_config)
                with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_STORED) as archive:
                    for row,close_ok,wide_ok,payloads in renderer.map(render_row,part.itertuples()):
                        item = dict(plot_id=row.plot_id, year=year, image_id=row.image_id,
                            geometry_sha256=row.geometry_sha256, image_geometry_basis=row.image_geometry_basis,
                            image_geometry_year=row.geometry_year, products={},
                            close_status='available' if close_ok else 'blank_source_tile' if row.need_close else 'reused_elsewhere',
                            wide_status='available' if wide_ok else 'blank_source_tile' if row.need_wide else 'reused_elsewhere')
                        for kind, payload in payloads.items():
                            name = f"{kind}/{row.image_id}." + ("png" if kind.endswith("mask") else "jpg")
                            write_member(archive, name, payload)
                            item["products"][kind] = dict(member=name, sha256=digest(payload), bytes=len(payload))
                            if committed == 0 and len(index) < 4:
                                qa = work / "qa" / name; qa.parent.mkdir(parents=True, exist_ok=True); qa.write_bytes(payload)
                        index.append(item)
                    write_member(archive, "index.json", json.dumps(index, sort_keys=True).encode())
                    write_member(archive, "source_tiles.json", json.dumps(tile_hashes, sort_keys=True).encode())
                timings['render_seconds'] += time.monotonic()-before
                before = time.monotonic()
                # Verify every saved image/mask and its identity before upload.
                with zipfile.ZipFile(target) as archive:
                    for row in index:
                        for product in row["products"].values():
                            payload = archive.read(product["member"])
                            assert digest(payload) == product["sha256"]
                            with Image.open(io.BytesIO(payload)) as image:
                                image.load(); assert image.size == (384,384)
                timings['verify_seconds'] += time.monotonic()-before
                before = time.monotonic()
                receipt = dict(batch=batch, year=year, rows=len(part), object=object_name,
                    identity_sha256=identity, sha256=sha(target), bytes=target.stat().st_size,
                    close_images=sum(r['close_status']=='available' for r in index), wide_images=sum(r['wide_status']=='available' for r in index),
                    close_requested=int(part.need_close.sum()),wide_requested=int(part.need_wide.sum()),
                    unavailable_modalities=sum((r['close_status']=='blank_source_tile')+(r['wide_status']=='blank_source_tile') for r in index),
                    pixels=384, image_recipe="original close Lanczos/JPEG92/masked; wide bilinear/JPEG92; separate masks",
                    source_work_sha256=sha(data / f"work_{year}.parquet"))
                cloud.upload(target, object_name)
                index_path = work / (batch + ".parquet")
                rows = [{**{k:v for k,v in r.items() if k != "products"}, "products_json": json.dumps(r["products"])} for r in index]
                pd.DataFrame(rows).to_parquet(index_path, index=False)
                cloud.upload(index_path, object_name + ".parquet")
                receipt["index_sha256"] = sha(index_path)
                receipt_path = work / (batch + ".json"); atomic_json(receipt_path, receipt)
                cloud.upload(receipt_path, object_name + ".json")
                timings['publish_seconds'] += time.monotonic()-before
                parts.append(receipt); done += len(part); committed += 1; committed_rows += len(part)
                assert target.resolve().is_relative_to(work.resolve())
                target.unlink(); index_path.unlink()
                progress(stage="crop_batch_committed", year=year, rows=done, total=len(frame), batch=batch,
                    new_shards=committed, close_images=receipt["close_images"], wide_images=receipt["wide_images"])
                if args.max_shards is not None and committed >= args.max_shards:
                    progress(stage="pilot_limit_reached", year=year, committed_shards=committed); return
            annual = dict(year=year, rows=len(frame), parts=parts, complete=done == len(frame),
                unavailable_modalities=sum(r.get('unavailable_modalities',0) for r in parts), work_sha256=sha(data/f"work_{year}.parquet"))
            ready = work / f"READY_{year}.json"; atomic_json(ready, annual)
            cloud.upload(ready, f"{prefix}/imagery/{year}/READY.json")
            complete_years.append(annual); progress(stage="year_complete", year=year, rows=done)
    result = dict(complete=True, years=complete_years, rows=sum(r["rows"] for r in complete_years),
        unavailable_modalities=sum(r['unavailable_modalities'] for r in complete_years),
        scope="New and missing close/wide imagery only; full release also requires verified reused archives and administrative features.")
    atomic_json(work / "IMAGERY_DELTA_COMPLETE.json", result)
    cloud.upload(work / "IMAGERY_DELTA_COMPLETE.json", prefix + "/imagery/DELTA_COMPLETE.json")
    progress(stage="complete", rows=result["rows"])


if __name__ == "__main__": main()
