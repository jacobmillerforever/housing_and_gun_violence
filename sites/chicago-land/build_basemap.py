"""Build the atlas's local Chicago basemap from the Census Bureau's 2025 TIGER/Line files."""
from pathlib import Path
import math
import json
import io
import zipfile

from PIL import Image, ImageDraw, ImageOps
import requests
import shapefile


ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).parent / "dist" / "assets"
CACHE = ROOT / "tmp" / "atlas-cartography"
EXTENT = [-88.13, 41.52, -87.28, 42.13]
WIDTH = 2048


def merc_y(latitude):
    return math.degrees(math.asinh(math.tan(math.radians(latitude))))


left, bottom, right, top = EXTENT
scale = WIDTH / (right - left)
north = merc_y(top)
height = round((north - merc_y(bottom)) * scale)


def position(lon, lat):
    return round((lon - left) * scale), round((north - merc_y(lat)) * scale)


def navigation_images():
    with Image.open(OUT / "chicago.webp") as city:
        city.thumbnail((960, 960), Image.Resampling.LANCZOS)
        city.save(OUT / "chicago-overview.webp", quality=75, method=6)
    cards = {"woodlawn": OUT / "woodlawn.webp",
             "ward27": OUT.parent / "ward27/media/ward-2025-preview.webp"}
    for name, source in cards.items():
        with Image.open(source) as photo:
            thumbnail = ImageOps.fit(photo, (164, 148), method=Image.Resampling.LANCZOS)
            thumbnail.save(OUT / (name + "-card.webp"), quality=66, method=6)


def records(layer, fips="17031"):
    path = CACHE / (layer + ".zip")
    if path.exists() and fips == "17031":
        payload = path.read_bytes()
    else:
        url = f"https://www2.census.gov/geo/tiger/TIGER2025/{layer.upper()}/tl_2025_{fips}_{layer}.zip"
        r = requests.get(url, timeout=65)
        r.raise_for_status()
        payload = r.content
    with zipfile.ZipFile(io.BytesIO(payload)) as z:
        streams = {ext: io.BytesIO(z.read(next(n for n in z.namelist() if n.endswith("." + ext))))
                   for ext in ("shp", "shx", "dbf")}
    with shapefile.Reader(**streams) as reader:
        for item in reader.iterShapeRecords(bbox=EXTENT):
            shape = item.shape
            starts = [*shape.parts, len(shape.points)]
            yield item.record, [[position(*p) for p in shape.points[a:b]] for a, b in zip(starts, starts[1:])]


def build():
    OUT.mkdir(exist_ok=True, parents=True)
    raster = Image.new("RGB", (WIDTH, height), "#edece5")
    draw = ImageDraw.Draw(raster)
    main_roads = []
    for county in ("17031", "17043", "18089", "17097", "17197"):
        for rec, lines in records("roads", county):
            if rec["MTFCC"] in ("S1100", "S1200"):
                main_roads.extend(lines)
            else:
                for p in lines:
                    draw.line(p, fill="#f9f9f4", width=2)
    for p in main_roads:
        draw.line(p, fill="#d5d1bd", width=5)
    for p in main_roads:
        draw.line(p, fill="#faf6e6", width=3)
    for county in ("17031", "18089", "17097"):
        for rec, rings in records("areawater", county):
            for p in rings:
                if len(p) >= 3:
                    draw.polygon(p, fill="#c8e0e5")
    raster.save(OUT / "chicago.webp", quality=77, method=6)
    (OUT / "basemap.json").write_text(json.dumps(EXTENT))
    with Image.open(ROOT / "paper/replication/data/aerials/1336-n-hamlin-ave-2021.png") as photograph:
        photograph.convert("RGB").save(OUT / "hamlin.webp", quality=85)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--navigation", action="store_true", help="Make small display images from the staged photographs and basemap.")
    if parser.parse_args().navigation:
        navigation_images()
    else:
        build()
