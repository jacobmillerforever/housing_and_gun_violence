"""Pack exact aerial outlines into small, spatially grouped display files."""
import gzip
import json
from pathlib import Path


DIST = Path(__file__).resolve().parent / "dist"
SCALE = 1_000_000_000  # The drill-down files store degrees to nine decimal places.


def integer(buffer, value):
    while value >= 128:
        buffer.append((value & 127) | 128)
        value >>= 7
    buffer.append(value)


def delta(buffer, value):
    integer(buffer, value * 2 if value >= 0 else -value * 2 - 1)


def spatial_chunks(areas):
    if len(areas) == 1 or sum(a["points"] for a in areas) <= 4_500:
        yield areas
        return
    # Split on the longer axis of the centers in approximate ground units.
    centers = [[(a["bounds"][i] + a["bounds"][i+2]) / 2 for a in areas] for i in (0, 1)]
    axis = 0 if (max(centers[0]) - min(centers[0])) * 0.75 > max(centers[1]) - min(centers[1]) else 1
    ordered = [a for _, a in sorted(zip(centers[axis], areas), key=lambda item: item[0])]
    total = sum(a["points"] for a in ordered)
    so_far = 0
    for i, area in enumerate(ordered[:-1], 1):
        so_far += area["points"]
        if so_far * 2 >= total:
            break
    yield from spatial_chunks(ordered[:i])
    yield from spatial_chunks(ordered[i:])


def encode(areas):
    # Separate the shape descriptors and coordinate streams so adjacent street
    # grid segments share a gzip dictionary even when their other axis varies.
    shapes, east, north = bytearray(), bytearray(), bytearray()
    previous_id = previous_x = previous_y = 0
    for area in sorted(areas, key=lambda a: int(a["id"])):
        area_id = int(area["id"])
        integer(shapes, area_id - previous_id)
        previous_id = area_id
        integer(shapes, len(area["rings"]))
        for ring in area["rings"]:
            integer(shapes, len(ring))
            for lon, lat in ring:
                x, y = round(lon * SCALE), round(lat * SCALE)
                delta(east, x - previous_x)
                delta(north, y - previous_y)
                previous_x, previous_y = x, y
    header = bytearray(b"CAB1")
    for value in (len(areas), len(shapes), len(east)):
        integer(header, value)
    return gzip.compress(header + shapes + east + north, compresslevel=9, mtime=0)


def build(layer):
    areas = []
    source = DIST / "citywide" / "areas" / layer
    for path in sorted(source.glob("*.json.gz")):
        with gzip.open(path, "rt", encoding="utf-8") as file:
            data = json.load(file)
        if path.name != f"{data['id']}.json.gz" or not data["rings"]:
            raise ValueError(f"Invalid outline in {path}.")
        rings = data["rings"]
        # Derive the envelope from the same rounded coordinates used for hits.
        points = [point for ring in rings for point in ring]
        xs, ys = zip(*points)
        areas.append(dict(id=data["id"], rings=rings, points=len(points),
                          bounds=(min(xs), min(ys), max(xs), max(ys))))
    if not areas:
        raise ValueError(f"No area outlines found under {source}.")
    destination = DIST / "assets" / "aerial-boundaries" / layer
    destination.mkdir(parents=True, exist_ok=True)
    chunks = []
    for i, chunk in enumerate(spatial_chunks(areas)):
        bounds = [a["bounds"] for a in chunk]
        chunks.append([min(b[0] for b in bounds), min(b[1] for b in bounds),
                       max(b[2] for b in bounds), max(b[3] for b in bounds)])
        (destination / f"{i}.bin.gz").write_bytes(encode(chunk))
    (destination / "index.json").write_text(json.dumps({"version":1,"chunks":chunks}, separators=(",",":")),
                                           encoding="utf-8")
    print(f"{layer}: {len(areas):,} areas in {len(chunks)} spatial chunks")


if __name__ == "__main__":
    for layer in ("groups", "wards"):
        build(layer)
