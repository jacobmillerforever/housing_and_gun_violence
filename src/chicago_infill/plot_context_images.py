"""Dated, unmasked surroundings for inspection; never a replacement model input."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import shapely

PIXELS = 1024
VERSION = 'did-cmap-surroundings-v1'


def context_bounds(geometry):
    """North-up square, at least 400 ft wide and 80 ft beyond every plot edge."""
    if geometry is None or geometry.is_empty or not geometry.is_valid:
        raise ValueError('A valid dated footprint is required')
    x0, y0, x1, y1 = geometry.bounds
    side = math.ceil(max(400, x1-x0+160, y1-y0+160) * 2) / 2
    left = math.floor(((x0+x1-side)/2)*2)/2
    bottom = math.floor(((y0+y1-side)/2)*2)/2
    return [left, bottom, left+side, bottom+side]


def outline_path(geometry, bounds, pixels=PIXELS):
    """Project every exterior/interior ring into the identical image extent."""
    x0, y0, x1, y1 = bounds
    if not shapely.box(*bounds).covers(geometry):
        raise ValueError('Context extent does not cover the full plot')
    commands = []
    for poly in shapely.get_parts(geometry):
        if poly.geom_type != 'Polygon':
            raise ValueError('Plot outline must contain only polygons')
        for ring in [poly.exterior, *poly.interiors]:
            points = [((x-x0)/(x1-x0)*pixels, (y1-y)/(y1-y0)*pixels) for x,y,*_ in ring.coords]
            commands.append('M '+' L '.join(f'{x:.3f},{y:.3f}' for x,y in points)+' Z')
    return ' '.join(commands)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class PlotContextImages:
    def __init__(self, directory, images):
        self.directory = Path(directory).resolve()
        ready = json.loads((self.directory/'READY.json').read_text(encoding='utf-8'))
        if ready['version'] != VERSION or digest(self.directory/'manifest.json') != ready['manifest_sha256']:
            raise ValueError('Surrounding imagery manifest changed')
        self.records = json.loads((self.directory/'manifest.json').read_text(encoding='utf-8'))['images']
        if set(self.records) != set(images):
            raise ValueError('Surroundings do not match the inspection sample')
        for identity, row in self.records.items():
            original = images[identity]
            if (row['plot_id'], row['year'], row.get('model_image_sha256')) != (
                    original['plot_id'], original['year'], original.get('image_sha256')):
                raise ValueError('Surroundings/model plot-year identity mismatch')

    def metadata(self, identity):
        row = self.records[identity]
        keys = ('status','reason','geometry_year','member_count','bounds','pixels','outline_path',
                'width_feet','imagery_year','imagery_date_precision','source_method','source_url')
        value = {k:row[k] for k in keys if k in row}
        if row['status'] == 'available':
            value['url'] = '/api/did-cmap/image?id='+identity+'&view=surroundings'
        return value

    def image(self, identity):
        row = self.records.get(identity)
        if not row or row['status'] != 'available':
            raise ValueError('Dated surrounding imagery unavailable')
        path = (self.directory/row['path']).resolve()
        if not path.is_relative_to(self.directory/'images'):
            raise ValueError('Surrounding image escaped its supplement')
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != row['sha256']:
            raise ValueError('Surrounding image checksum changed')
        return content, 'image/jpeg'
