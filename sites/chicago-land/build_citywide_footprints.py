"""Pack the true annual model footprints once for every scored Chicago plot."""
from collections import defaultdict
from contextlib import ExitStack
import gzip
import hashlib
import json
import tempfile
import zlib

import atlas_inputs as atlas

import numpy as np
import pyarrow.parquet as pq
import shapely

from build_citywide_geography import DEST, ORIGIN, WORK, roster, write
from build_geo import TO_WORLD, packed_rings, projected
from build_pilot import SAMPLE, YEARS


def source_batches():
    columns = ['plot_id','geometry_wkb','geometry_year','image_geometry_basis','geometry_sha256']
    readers = [pq.ParquetFile(path) for path in atlas.files("annual")]
    return zip(*(reader.iter_batches(batch_size=1200,columns=columns,use_threads=False)
                 for reader in readers), strict=True)


def export():
    shards, shard_by_group, assignments = roster()
    WORK.mkdir(exist_ok=True,parents=True)
    empty_years = lambda: {str(y):{'overrides':[], 'referenceYears':[]} for y in YEARS}
    total = refs = variants = 0
    # Partition the output stream by region so final packing doesn't hold a whole
    # city's rings in RAM. Temporary partitions are compressed and auto-removed.
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        from pathlib import Path
        tmp = Path(tmp)
        with ExitStack() as stack:
            spool = [stack.enter_context(gzip.open(tmp/f'{n}.gz','wb',compresslevel=1)) for n in range(40)]
            for number,batches in enumerate(source_batches()):
                ids = batches[-1].column(0).to_pylist()
                if any(not b.column(0).equals(batches[-1].column(0)) for b in batches):
                    raise ValueError('Annual source plot order differs')
                targets = [(i,pid) for i,pid in enumerate(ids) if pid in assignments]
                rows = [b.to_pydict() for b in batches]
                unique, lookups = {}, []
                for i,pid in targets:
                    versions, vintage = [], []
                    for year,record in zip(YEARS,rows,strict=True):
                        wkb = record['geometry_wkb'][i]
                        if not wkb or hashlib.sha256(wkb).hexdigest()!=record['geometry_sha256'][i]:
                            raise ValueError(f'Bad model footprint for {pid} in {year}')
                        versions.append(unique.setdefault(wkb,len(unique)))
                        gy = record['geometry_year'][i]
                        if record['image_geometry_basis'][i]!='dated_parcel' or gy!=year:
                            vintage.append((year,gy))
                    lookups.append((pid,versions,vintage))
                raw = np.array(list(unique),dtype=object)
                if not len(raw):
                    continue
                rings = packed_rings(raw,ORIGIN)
                points = projected(shapely.point_on_surface(shapely.from_wkb(raw)), TO_WORLD)
                loc = shapely.get_coordinates(points).round(6).tolist()
                drawn = [xy+[r] for xy,r in zip(loc,rings,strict=True)]
                for pid,versions,vintage in lookups:
                    gid, position = assignments[pid]
                    base = drawn[versions[-1]]
                    if not base[2]:
                        raise ValueError(f'Empty 2025 geometry for {pid}')
                    shapes, indices = [], []
                    for version in versions:
                        geom = drawn[version]
                        if geom == base:
                            indices.append(-1)
                        else:
                            if geom not in shapes:
                                shapes.append(geom)
                            indices.append(shapes.index(geom))
                    total += 1
                    refs += len(vintage)
                    variants += len(shapes)
                    if shapes or vintage:
                        shard = shard_by_group[gid]
                        part = zlib.crc32(shard.encode())%len(spool)
                        payload = [shard,gid,position,shapes,indices,vintage]
                        spool[part].write(json.dumps(payload,separators=(',',':')).encode()+b'\n')
                if number%50==0:
                    print(f'Footprints: {total:,} plots, {variants:,} historical variants',flush=True)
        if total!=len(assignments):
            raise ValueError('Model geography roster incomplete')
        for n in range(40):
            partition = {s:{gid:{'shapes':[], 'years':empty_years()} for gid in gids}
                         for s,gids in shards.items() if zlib.crc32(s.encode())%40==n}
            with gzip.open(tmp/f'{n}.gz') as stream:
                for line in stream:
                    shard,gid,i,shapes,indices,vintage=json.loads(line)
                    group=partition[shard][gid]
                    offset=len(group['shapes'])
                    group['shapes'].extend(shapes)
                    for y,k in zip(YEARS,indices,strict=True):
                        if k>=0:
                            group['years'][str(y)]['overrides'].append([i,offset+k])
                    for y,gy in vintage:
                        group['years'][str(y)]['referenceYears'].append([i,gy])
            for shard,groups in partition.items():
                write(DEST/'footprints'/f'{shard}.json.gz',groups)
    print(f'Packed {total:,} plots x 16, {variants:,} distinct earlier footprints and {refs:,} reference years.',flush=True)


if __name__=='__main__':
    export()
