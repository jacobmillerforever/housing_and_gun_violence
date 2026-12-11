"""Check atlas registration by sampling native USDA pixels at known map coordinates."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import io
import math
from urllib.parse import urlsplit

import certifi
import numpy as np
from PIL import Image
from pyproj import Transformer
from scipy.ndimage import gaussian_filter, map_coordinates
from scipy.optimize import minimize
from shapely.geometry import Point, shape

from build_city_aerials import HALF, MAX_Z, OUTPUT, SIZE, STAC_NAIP, STATE_NAIP, bounds, catalog
from city_aerial_sources import MERCATOR, WORK, container_token, raster_modules, read, save
from verify_city_aerials import CONTROLS, api, client


def native_sample(item, map_x, map_y):
    """Sample the original USDA raster without using the atlas warp or export routine."""
    rasterio = raster_modules()
    from rasterio.windows import Window

    href = item["assets"]["image"]["href"]
    source = urlsplit(href)
    account = source.hostname.split(".")[0]
    container = source.path.strip("/").split("/")[0]
    signed_url = href + "?" + container_token(account, container)
    settings = {
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "CURL_CA_BUNDLE": certifi.where(),
        "GDAL_HTTP_TIMEOUT": "40",
        "GDAL_HTTP_MAX_RETRY": "1",
        "CPL_VSIL_CURL_USE_HEAD": "NO",
    }
    with rasterio.Env(**settings), rasterio.open(signed_url) as dataset:
        transform = Transformer.from_crs(3857, dataset.crs, always_xy=True)
        u, v = (~dataset.transform) * transform.transform(map_x, map_y)
        left, top = math.floor(u.min()) - 4, math.floor(v.min()) - 4
        right, bottom = math.ceil(u.max()) + 4, math.ceil(v.max()) + 4
        if left < 0 or top < 0 or right > dataset.width or bottom > dataset.height:
            return None
        window = Window(left, top, right - left, bottom - top)
        rgb = dataset.read([1, 2, 3], window=window)
        ground_resolution = abs(dataset.transform.a)

    gray = np.einsum("ijk,i->jk", rgb, [.299, .587, .114])
    gray = gaussian_filter(gray, max(.1, .4 * .89 / ground_resolution))
    # Affine pixel coordinates count from the corner. Sample gray at pixel centers.
    surface = map_coordinates(gray, [v - .5 - top, u - .5 - left], order=1, prefilter=False)
    if np.percentile(surface, 5) < 1 or surface.std() < 5:
        return None
    return surface.ravel()


def fit_shift(display, rows, cols, reference, step):
    scores = {}
    for dy in range(-3, 4):
        for dx in range(-3, 4):
            sample = display[rows + dy, cols + dx].ravel()
            scores[dx, dy] = float(np.corrcoef(sample, reference)[0, 1])
    best = max(scores, key=scores.get)

    def error(offset):
        sample = map_coordinates(display, [rows + offset[1], cols + offset[0]],
                                 order=1, prefilter=False)
        return 1 - float(np.corrcoef(sample.ravel(), reference)[0, 1])

    fit = minimize(error, best, method="Powell", bounds=[(v - 1, v + 1) for v in best],
                   options={"xtol": .005, "ftol": 1e-7, "maxiter": 6})
    dx, dy = map(float, fit.x)
    return {
        "bestShiftPixels": list(best),
        "zeroShiftCorrelation": round(scores[0, 0], 4),
        "bestCorrelation": round(scores[best], 4),
        "subpixelCorrelation": round(1 - float(fit.fun), 4),
        "sourceSampleOffset3857Meters": [round(dx * step, 3), round(-dy * step, 3)],
    }


def check(year, federal_mirror=False):
    if federal_mirror and year != 2023:
        raise ValueError("The federal comparison uses its 2023-only image service")
    if federal_mirror:
        from city_usda_mirror import photo
    else:
        session = client()
        index = read(OUTPUT / str(year) / "index.json")[str(MAX_Z)]
    items = catalog("naip", year)
    span = 2 * HALF / (2 ** MAX_Z)
    step = span / SIZE

    def control(name):
        point = CONTROLS[name]
        mx, my = MERCATOR.transform(*point)
        x, y = math.floor((mx + HALF) / span), math.floor((HALF - my) / span)
        if federal_mirror:
            image, _ = photo(bounds(MAX_Z, x, y), SIZE, SIZE)
        else:
            index_row = index[str(y)]
            pos = next(i for i in range(0, len(index_row), 3) if index_row[i] == x)
            start, length = index_row[pos + 1:pos + 3]
            headers = {"Range": f"bytes={start}-{start + length - 1}"}
            response = session.get(api(year, "tiles.bin"), params={"alt": "media"},
                                   headers=headers, timeout=45)
            if response.status_code != 206 or len(response.content) != length:
                raise ValueError(f"Invalid USDA display range at {name}, {year}")
            image = Image.open(io.BytesIO(response.content))
        display = np.array(image.convert("L")).astype(float)

        left, _, _, top = bounds(MAX_Z, x, y)
        cx = max(42, min(SIZE - 42, round((mx - left) / step - .5)))
        cy = max(42, min(SIZE - 42, round((top - my) / step - .5)))
        cols, rows = np.meshgrid(np.arange(cx - 36, cx + 37), np.arange(cy - 36, cy + 37))
        map_x, map_y = left + (cols + .5) * step, top - (rows + .5) * step
        candidates = []
        for item in items:
            if not shape(item["geometry"]).covers(Point(*point)):
                continue
            reference = native_sample(item, map_x, map_y)
            if reference is None:
                continue
            result = fit_shift(display, rows, cols, reference, step)
            result["sourceItem"] = item["id"]
            result["captureDate"] = item["properties"]["datetime"][:10]
            candidates.append(result)
        if not candidates:
            return name, None
        return name, max(candidates, key=lambda r: r["subpixelCorrelation"])

    with ThreadPoolExecutor(3) as pool:
        results = {name: info for name, info in pool.map(control, CONTROLS) if info}
    high = [r for r in results.values() if r["subpixelCorrelation"] > .9]
    if len(high) < 6:
        raise ValueError(f"Too few high-correlation USDA controls in {year}: {results}")
    shifts = np.array([r["sourceSampleOffset3857Meters"] for r in high])
    median = np.median(shifts, axis=0)
    deviation = np.median(abs(shifts - median), axis=0)
    if max(deviation) > .45 or (year in STAC_NAIP and max(abs(median)) > .4):
        raise ValueError(f"Review USDA image alignment in {year}: median {median}, MAD {deviation}")
    folder = "usda-mirror-alignment" if federal_mirror else "usda-alignment"
    save(WORK / folder / f"{year}.json", results)
    print(year, len(high), "controls; sample offsets in EPSG:3857 metres", median.tolist(),
          "MAD", deviation.tolist(), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--years", type=int, nargs="+", required=True,
                        choices=sorted(STATE_NAIP | STAC_NAIP))
    parser.add_argument("--federal-mirror", action="store_true",
                        help="Check the federal 2023 USDA mirror for recovery of unavailable source windows")
    args = parser.parse_args()
    for year in args.years:
        check(year, args.federal_mirror)
