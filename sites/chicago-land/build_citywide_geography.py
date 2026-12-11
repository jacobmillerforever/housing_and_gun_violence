"""Shared geographic definitions for the 2010–2025 citywide atlas build."""
from collections import Counter, defaultdict
from functools import lru_cache
import gzip
import json
from pathlib import Path

import numpy as np
import pandas as pd
import shapefile
import shapely
from shapely.geometry import shape

from build_geo import OUT, PORTAL, ROOT, TO_WORLD, drawing_rings, write_asset
from build_pilot import SITE


DEST = SITE / 'dist/citywide'
WORK = ROOT / 'tmp/atlas-citywide-geography'
ORIGIN = np.array([-87.94, 41.64])


def read(path):
    return json.loads(gzip.decompress(path.read_bytes()))


def write(path, obj):
    path.parent.mkdir(exist_ok=True, parents=True)
    write_asset(path, obj)


@lru_cache(maxsize=1)
def geography():
    city_file = next((ROOT / 'data/raw/chicago_boundary').glob('*/sample.json'))
    city = shapely.make_valid(shape(json.loads(city_file.read_bytes())[0]['the_geom']))
    shapely.prepare(city)
    source = ROOT / 'data/raw/census_block_groups_2020/tl_2020_17_bg.zip'
    groups, clipped = {}, {}
    with shapefile.Reader(str(source)) as census:
        for row in census.iterShapeRecords(bbox=city.bounds):
            polygon = shapely.make_valid(shape(row.shape.__geo_interface__))
            if not city.intersects(polygon):
                continue
            inside = city.intersection(polygon)
            if inside.area > 0:
                parts = [p for p in shapely.get_parts(inside) if p.geom_type == 'Polygon']
                if not parts:
                    raise ValueError(f'Missing polygonal intersection for {row.record.GEOID}')
                groups[row.record.GEOID] = polygon
                clipped[row.record.GEOID] = shapely.union_all(parts)
    raw = json.loads((PORTAL / 'ward_rows.json').read_bytes())
    wards = {r['ward']:shape(r['the_geom']) for r in raw}
    if len(groups) != 2313 or len(wards) != 50:
        raise ValueError('City coverage does not match the audited source vintages')
    return city, pd.Series(groups).sort_index(), clipped, wards


@lru_cache(maxsize=1)
def supplemental_rows():
    city, groups, _, _ = geography()
    rows = read(OUT / 'groups/unassigned.json.gz')
    result = defaultdict(list)
    for row in rows['rows']:
        point = shapely.Point(row[1], row[2])
        hits = sorted(groups.index[shapely.covers(groups.values, point)])
        if not hits or not city.covers(point):
            raise ValueError(f'Unassigned scored plot outside mapped Chicago: {row[0]}')
        result[hits[0]].append(row)
    if sum(map(len,result.values())) != 11:
        raise ValueError('Unexpected number of outside-panel plots')
    return rows['origin'], result


def base_input(group):
    old = OUT / 'groups' / f'{group}.json.gz'
    if old.exists():
        obj = read(old)
    else:
        origin, extras = supplemental_rows()
        obj = {'origin':origin, 'rows':extras.get(group, [])}
    obj['rows'].sort(key=lambda row:row[0])
    return obj


@lru_cache(maxsize=1)
def roster():
    _, groups, _, _ = geography()
    assignments = {}
    neighborhoods = defaultdict(list)
    for group_id in groups.index:
        rows = base_input(group_id)['rows']
        if not rows:
            continue
        main_ward = Counter(row[7] for row in rows).most_common(1)[0][0]
        neighborhoods[main_ward].append((group_id,len(rows)))
    # Consecutive BGs in a ward usually fit in one network request. A BG is
    # never split. Cross-ward parcels keep their original individual ward IDs.
    shards, index = {}, {}
    for ward, entries in sorted(neighborhoods.items()):
        bucket, size, number = [], 0, 0
        for gid, count in entries:
            if bucket and size + count > 950:
                shards[f'{ward or "0"}-{number}'] = bucket
                bucket, size, number = [], 0, number+1
            index[gid] = f'{ward or "0"}-{number}'
            bucket.append(gid)
            size += count
        if bucket:
            shards[f'{ward or "0"}-{number}'] = bucket
    for gid in index:
        for i,row in enumerate(base_input(gid)['rows']):
            if row[0] in assignments:
                raise ValueError(f'Duplicate public plot {row[0]}')
            assignments[row[0]] = (gid, i)
    if len(assignments) != 498820 or len(index) != 2160:
        raise ValueError('Map roster does not reconcile to scored plots')
    return shards, index, assignments


def area_shape(geometry, precision):
    return dict(rings=drawing_rings(geometry,precision),bounds=list(geometry.bounds))
