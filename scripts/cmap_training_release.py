"""Download verified training tables and read image members from private GCS.

Usage on a machine with Google application default credentials:
  python cmap_training_release.py --manifest gs://BUCKET/.../manifest.json --output ./data
Requires duckdb, pillow, requests, google-auth and context_cloud_common.py.
No model training is performed.
"""
from collections import defaultdict
from pathlib import Path, PurePosixPath
import argparse
import hashlib
import io
import json
import zipfile

from context_cloud_common import Cloud, atomic_json, request, sha


class GCSZip(io.RawIOBase):
    """Seekable generation-pinned GCS ranges for zipfile, without full downloads."""
    def __init__(self, cloud, name, generation):
        self.cloud = cloud
        self.name = name
        self.generation = str(generation)
        metadata = cloud.metadata(name)
        if not metadata or str(metadata['generation']) != self.generation:
            raise ValueError('Image archive generation differs from the release')
        self.size = int(metadata['size']); self.pos = 0; self.cache = []

    def seekable(self): return True
    def readable(self): return True
    def tell(self): return self.pos
    def seek(self, offset, whence=0):
        self.pos = int(offset if whence == 0 else self.pos+offset if whence == 1 else self.size+offset)
        if self.pos < 0: raise ValueError('Negative archive offset')
        return self.pos

    def read(self, count=-1):
        if count < 0: count = self.size-self.pos
        count = min(count, self.size-self.pos)
        if count <= 0: return b''
        start = self.pos; end = start+count
        for a, b, data in self.cache:
            if a <= start and end <= b:
                self.pos = end; return data[start-a:end-a]
        stop = min(self.size, max(end, start+65536))
        response = request(self.cloud.session, 'GET', self.cloud.object_url(self.name),
            params={'alt': 'media', 'generation': self.generation},
            headers={'Range': f'bytes={start}-{stop-1}'}, stream=True)
        try:
            response.raise_for_status()
            if response.status_code != 206 or response.headers.get('Content-Range') != f'bytes {start}-{stop-1}/{self.size}':
                raise ValueError('GCS did not return the exact pinned byte range')
            data = response.content
            if len(data) != stop-start: raise ValueError('Truncated image archive range')
        finally:
            response.close()
        self.cache.append((start, stop, data)); self.cache = self.cache[-8:]
        self.pos = end
        return data[:count]


def read_image(row, kind, cloud=None):
    assert kind in ['close', 'wide']
    if not row[kind+'_available']: raise ValueError('Requested image is documented unavailable')
    cloud = cloud or Cloud(row[kind+'_bucket'])
    assert cloud.bucket == row[kind+'_bucket']
    with GCSZip(cloud, row[kind+'_archive_object'], row[kind+'_generation']) as remote:
        with zipfile.ZipFile(remote) as archive:
            payload = archive.read(row[kind+'_member'])
    if hashlib.sha256(payload).hexdigest() != row[kind+'_image_sha256']:
        raise ValueError('Image member hash differs from the release')
    from PIL import Image
    with Image.open(io.BytesIO(payload)) as image:
        image.load()
        if image.mode != 'RGB' or image.size != (384, 384): raise ValueError('Unexpected image shape')
    return payload


def safe_destination(root, relative):
    logical = PurePosixPath(relative)
    if logical.is_absolute() or '..' in logical.parts or '\\' in relative or ':' in relative:
        raise ValueError('Invalid relative release path')
    target = Path(root).joinpath(*logical.parts)
    if not target.resolve().is_relative_to(Path(root).resolve()): raise ValueError('Release path escapes its folder')
    return target


def fetch_assets(manifest, root, cloud=None):
    for asset in manifest['assets']:
        client = cloud or Cloud(asset['bucket'])
        assert client.bucket == asset['bucket']
        target = safe_destination(root, asset['path'])
        obj = client.metadata(asset['object'])
        if not obj or str(obj['generation']) != str(asset['generation']) or obj.get('md5Hash') != asset['md5Hash']:
            raise ValueError('Training asset changed: '+asset['path'])
        client.download(asset['object'], target, asset['sha256'])
        if target.stat().st_size != asset['bytes']: raise ValueError('Training asset size changed')


def open_catalog(root, manifest=None, *, allow_read_only_audit=False):
    import duckdb
    root = Path(root)
    manifest = manifest or json.loads((root/'manifest.json').read_text())
    if not manifest['ready_for_training'] and not (allow_read_only_audit and manifest.get('read_only_audit')):
        raise ValueError('Release is not ready')
    c = duckdb.connect(config={'threads': 2, 'memory_limit': '700MB', 'temp_directory': str(root/'spill')})
    tables = defaultdict(list)
    for asset in manifest['assets']:
        if not asset.get('view'): continue
        view = asset['view']
        if not view.replace('_', '').isalnum(): raise ValueError('Invalid table name')
        tables[view].append(str(safe_destination(root, asset['path'])))
    for name, paths in tables.items():
        c.read_parquet(paths, union_by_name=True).create_view(name)
    return c


def smoke_cloud_release(manifest, cloud, root):
    """Read a complete year partition and paired image bytes from actual GCS."""
    root = Path(root); root.mkdir(parents=True, exist_ok=True)
    selection = {'predictors/year_2023.parquet', 'metadata/year_2023.parquet',
        'images/year_2023.parquet', 'supervised/year_2023.parquet', 'feature_contract.json'}
    assets = [a for a in manifest['assets'] if a['path'] in selection]
    assert len(assets) == len(selection)
    partial = dict(manifest, assets=assets)
    fetch_assets(partial, root, cloud)
    c = open_catalog(root, partial)
    contract = json.loads((root/'feature_contract.json').read_text())
    assert [r[0] for r in c.execute('DESCRIBE training_predictors').fetchall()] == ['plot_id']+contract['features']
    counts = {}
    for table in ['training_predictors', 'training_metadata', 'training_images', 'supervised_cmap_rows']:
        count, plots, years = c.execute(f'SELECT count(*),count(DISTINCT plot_id),count(DISTINCT year) FROM {table}').fetchone()
        assert count == plots == manifest['expected_properties'] and years == 1
        counts[table] = count
    joined = c.execute('''SELECT count(*) FROM training_predictors p
        JOIN training_metadata m USING(plot_id,year) JOIN training_images i USING(plot_id,year)
        JOIN supervised_cmap_rows s USING(plot_id,year)''').fetchone()[0]
    assert joined == manifest['expected_properties']
    frame = c.execute('''SELECT i.* FROM training_images i JOIN supervised_cmap_rows s USING(plot_id,year)
        WHERE s.training_eligible ORDER BY i.plot_id LIMIT 1''').fetchdf()
    assert len(frame) == 1
    row = frame.iloc[0].to_dict()
    read_image(row, 'close', cloud); read_image(row, 'wide', cloud)
    c.close()
    result = dict(verified=True, year=2023, rows=counts, joined_rows=joined, image_id=row['image_id'],
        verified_image_modalities=['close', 'wide'], checks='Cloud bytes, file SHA256, schema, unique keys, target joins and image member SHA256/decoding')
    atomic_json(root/'VERIFIED.json', result)
    for asset in assets:
        target = safe_destination(root, asset['path'])
        target.unlink()
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--manifest', required=True); parser.add_argument('--manifest-sha256')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not args.manifest.startswith('gs://'): raise ValueError('Expected a private GCS manifest URI')
    bucket, name = args.manifest[5:].split('/', 1)
    cloud = Cloud(bucket); args.output.mkdir(parents=True, exist_ok=True)
    path = args.output/'manifest.json'
    cloud.download(name, path, args.manifest_sha256)
    manifest = json.loads(path.read_text())
    if not manifest['ready_for_training']: raise ValueError('Release is not ready')
    fetch_assets(manifest, args.output, cloud)
    c = open_catalog(args.output, manifest)
    print(json.dumps(dict(verified=True, tables=c.execute('SHOW TABLES').fetchall(), directory=str(args.output))))
    c.close()


if __name__ == '__main__': main()
