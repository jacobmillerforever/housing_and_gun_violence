"""Cache two year-specific Cook County context images and their exact Web Mercator extents."""

import gzip
from io import BytesIO
import json
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, ImageStat
from pyproj import Transformer
import requests


DATA = Path(__file__).resolve().parent / "dist/data"
SERVICE = "https://gis.cookcountyil.gov/imagery/rest/services/CookOrtho2025/ImageServer/exportImage"
TO_MAP = Transformer.from_crs(4326, 3857, always_xy=True)
TO_LONLAT = Transformer.from_crs(3857, 4326, always_xy=True)
EXAMPLES = ("170312307003", "170312607001")


def fetch(bounds):
    west, south, east, north = TO_MAP.transform_bounds(*bounds)
    # The map starts at the selected block group. Allow 60% of its longer dimension
    # on each side so the whole immediate neighborhood remains visible while panning.
    side = max(east - west, north - south) * 2.2
    cx, cy = (west + east) / 2, (south + north) / 2
    bbox = [cx - side / 2, cy - side / 2, cx + side / 2, cy + side / 2]
    params = dict(f="json", bbox=",".join(f"{v:.4f}" for v in bbox), bboxSR=3857,
                  imageSR=3857, size="960,960", format="jpg", bandIds="0,1,2",
                  interpolation="RSP_BilinearInterpolation")
    response = requests.get(SERVICE, params=params, timeout=(10, 50))
    response.raise_for_status()
    meta = response.json()
    if "error" in meta:
        raise RuntimeError(meta["error"])
    extent = meta["extent"]
    reference = extent["spatialReference"]
    assert reference.get("latestWkid", reference["wkid"]) in (3857, 102100)
    assert urlsplit(meta["href"]).hostname == urlsplit(SERVICE).hostname
    assert meta["width"] == meta["height"] == 960
    image_data = requests.get(meta["href"], timeout=(10, 50))
    image_data.raise_for_status()
    image = Image.open(BytesIO(image_data.content)).convert("RGB")
    assert image.size == (960, 960) and min(ImageStat.Stat(image).stddev) > 8
    actual = [extent[k] for k in ("xmin", "ymin", "xmax", "ymax")]
    assert max(abs(v - w) for v, w in zip(actual, bbox)) < 0.02
    return image, [round(v, 9) for v in TO_LONLAT.transform_bounds(*actual)]


def main():
    directory = DATA / "aerial"
    directory.mkdir(exist_ok=True)
    with gzip.open(DATA / "groups.json.gz", "rt", encoding="utf8") as stream:
        areas = {a["id"]: a for a in json.load(stream)["areas"]}
    index = {}
    for group in EXAMPLES:
        image, index[group] = fetch(areas[group]["bounds"])
        for width in (960, 832, 736, 640):
            candidate = image if width == 960 else image.resize((width, width), Image.Resampling.LANCZOS)
            for quality in (74, 62, 52, 43):
                encoded = BytesIO()
                candidate.save(encoded, "WEBP", quality=quality, method=6)
                content = encoded.getvalue()
                if len(content) <= 120_000:
                    break
            if len(content) <= 120_000:
                break
        assert len(content) <= 120_000
        (directory / f"{group}.webp").write_bytes(content)
        print(group, index[group], candidate.size, len(content), flush=True)
    (directory / "index.json").write_text(json.dumps(index, separators=(",", ":")), encoding="utf8")


if __name__ == "__main__":
    main()
