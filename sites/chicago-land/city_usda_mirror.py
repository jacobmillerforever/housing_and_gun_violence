"""Read the matching USDA source rasters from Interior's year-specific image service."""
from functools import lru_cache
import io
import json
import math

import numpy as np
from PIL import Image
from pyproj import Transformer
from shapely.geometry import box

from build_city_aerials import REGION, naip_items, response
from city_aerial_sources import WORK, city_shape, raster_modules, read, save


URL = 'https://imagery.geoplatform.gov/iipp/rest/services/NAIP/NAIP2023_CONUS/ImageServer'
UTM = Transformer.from_crs(3857, 26916, always_xy=True)


@lru_cache(maxsize=1)
def sources():
    stamp = WORK / 'catalog' / 'federal-naip-2023-source-ids.json'
    if stamp.exists():
        rows = read(stamp)
    else:
        w, s, e, n = city_shape().bounds
        geometry = {'xmin': w, 'ymin': s, 'xmax': e, 'ymax': n, 'spatialReference': {'wkid': 4326}}
        params = {'f': 'json', 'geometry': json.dumps(geometry), 'geometryType': 'esriGeometryEnvelope',
                  'spatialRel': 'esriSpatialRelIntersects', 'returnGeometry': 'false',
                  'where': '1=1', 'resultRecordCount': 300,
                  'outFields': 'name,objectid,state,year,resolution,category'}
        page = response(URL + '/query', params).json()
        if 'error' in page or page.get('exceededTransferLimit'):
            raise ValueError('Incomplete federal NAIP source catalog')
        rows = [feature['attributes'] for feature in page['features']]
        save(stamp, rows)
    by_name = {row['name']: row for row in rows if int(row['category']) == 1}
    result = []
    for item, extent in naip_items(2023):
        if not REGION.intersects(extent):
            continue
        name = item['id'].removeprefix('il_')
        row = by_name.get(name)
        if (not row or int(row['year']) != 2023 or row['state'] != 'IL'
                or float(row['resolution']) != item['properties']['gsd']
                or item['properties']['datetime'][:10] != '2023-07-10'):
            raise ValueError(f'Unmatched dated USDA input {name}')
        result.append((row['objectid'], extent))
    return result


def photo(bounds, width, height):
    area = box(*bounds)
    ids = [object_id for object_id, extent in sources() if extent.intersects(area)]
    if not ids:
        return Image.new('RGBA', (width, height)), None
    rule = {'mosaicMethod': 'esriMosaicLockRaster', 'lockRasterIds': ids[::-1], 'mosaicOperation': 'MT_FIRST'}
    # Request on the USDA UTM grid. The producer's rasters share a 0.3 m
    # pixel lattice; a 0.9 m export matches the atlas display resolution.
    resolution = .9
    l, b, r, t = UTM.transform_bounds(*bounds)
    left, bottom = math.floor(l / resolution) - 2, math.floor(b / resolution) - 2
    right, top = math.ceil(r / resolution) + 2, math.ceil(t / resolution) + 2
    request_bounds = tuple(v * resolution for v in (left, bottom, right, top))
    dimensions = (right - left, top - bottom)
    params = {'f': 'image', 'bbox': ','.join(f'{v:.6f}' for v in request_bounds), 'bboxSR': 26916, 'imageSR': 26916,
              'size': f'{dimensions[0]},{dimensions[1]}', 'bandIds': '0,1,2', 'format': 'jpgpng', 'compressionQuality': '94',
              'mosaicRule': json.dumps(rule, separators=(',', ':')), 'interpolation': 'RSP_BilinearInterpolation',
              'adjustAspectRatio': 'false'}
    payload = response(URL + '/exportImage', params)
    with Image.open(io.BytesIO(payload.content)) as image:
        if image.size != dimensions:
            raise ValueError('Unexpected federal USDA image export size')
        rgba = image.convert('RGBA')
    rasterio = raster_modules()
    from rasterio.warp import reproject
    target = np.zeros((4, height, width), dtype=np.uint8)
    reproject(np.array(rgba).transpose(2,0,1), target,
              src_crs='EPSG:26916', dst_crs='EPSG:3857',
              src_transform=rasterio.transform.from_bounds(*request_bounds, *dimensions),
              dst_transform=rasterio.transform.from_bounds(*bounds, width, height),
              src_alpha=4, dst_alpha=4, resampling=rasterio.enums.Resampling.bilinear)
    return Image.fromarray(target.transpose(1,2,0)), None
