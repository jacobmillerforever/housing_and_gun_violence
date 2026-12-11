"""Pack exact map rows and annual footprint changes for each selectable area."""
import argparse
import base64
from collections import defaultdict
import gzip
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parent / "dist/citywide"
OUT = ROOT / "parcel-map"
ORIGIN = [-87940000, 41640000]
FIRST_BATCH, OTHER_BATCH = 160, 1250


def read(path):
    return json.loads(gzip.decompress(path.read_bytes()))


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def micro(value):
    coord = round(value * 1_000_000)
    if coord / 1_000_000 != value:
        raise ValueError("The displayed coordinates exceed the expected precision")
    return coord


def relative_rings(rings, x, y):
    return [[value - (x if i % 2 == 0 else y) for i, value in enumerate(ring)]
            for ring in rings]


def ring_rotation(base, ring):
    """Most earlier outlines differ only in which corner is listed first."""
    if len(base) == len(ring):
        for start in range(0, len(ring), 2):
            if ring == base[start:] + base[:start]:
                return start // 2
    return None


def alternative(base, shape):
    x, y = micro(shape[0]), micro(shape[1])
    rings = []
    for i, ring in enumerate(shape[2]):
        turn = ring_rotation(base[10][i], ring) if i < len(base[10]) else None
        rings.append(turn if turn is not None else
                     relative_rings([ring], x - ORIGIN[0], y - ORIGIN[1])[0])
    return [x - micro(base[1]), y - micro(base[2]), rings]


def group_records(base, history):
    if [micro(v) for v in base["origin"]] != ORIGIN:
        raise ValueError("Unexpected coordinate origin")
    rows = base["rows"]
    masks = [defaultdict(int) for _ in rows]
    references = [defaultdict(int) for _ in rows]
    for year in range(2010, 2025):
        entry = history["years"][str(year)]
        bit = 1 << (year - 2010)
        for idx, shape in entry["overrides"]:
            masks[idx][shape] |= bit
        for idx, vintage in entry["referenceYears"]:
            references[idx][vintage] |= bit
    arrivals = dict(base["arrivals"])
    for i, r in enumerate(rows):
        assert len(r) == 19 and r[3] == r[14][-1] and r[9] == r[15][0]
        assert all(len(pin) == 10 and pin.isdigit() for pin in r[15])
        assert r[0].startswith("plot_") and len(r[0]) == 25
        alt = [[mask, *alternative(r, history["shapes"][shape])] for shape, mask in masks[i].items()]
        yield r, arrivals.get(i, 0), alt, list(references[i].items())


def pack(records):
    # Store like fields together so repeated street names and corner offsets compress.
    # The column order and 2025 display row contract are decoded in parcel-map.js.
    ids = bytearray()
    points, pins, rings, labels, info, streets, changes = [], [], [], [], [], [], []
    x = y = pin = 0
    for i, (r, arrival, alternatives, references) in enumerate(records):
        ids.extend(bytes.fromhex(r[0][5:]))
        lon, lat = micro(r[1]) - ORIGIN[0], micro(r[2]) - ORIGIN[1]
        points.extend((lon - x, lat - y))
        x, y = lon, lat
        rep = int(r[9])
        pins.append(rep - pin)
        pin = rep
        rings.append(relative_rings(r[10], x, y))
        labels.append(r[14])
        info.append([r[4], r[5], r[6], r[7], r[8], r[11], r[12], r[16], r[17], r[18]])
        streets.append(r[13])
        if len(r[15]) > 1 or arrival or alternatives or references:
            changes.append([i, [int(v) - rep for v in r[15][1:]], arrival, alternatives, references])
    return [1, base64.b64encode(ids).decode(), points, pins, rings, labels, info, streets, changes]


def write(relative, records, incidents=None):
    output = OUT / (relative + ".json.gz")
    output.parent.mkdir(parents=True, exist_ok=True)
    dataset = pack(records)
    if incidents is not None:
        dataset.append(incidents)
    body = gzip.compress(compact(dataset), compresslevel=6, mtime=0)
    temp = output.with_suffix(".tmp")
    temp.write_bytes(body)
    temp.replace(output)
    return len(body)


def groups_in(shard_path):
    base = read(shard_path)
    history = read(ROOT / "footprints" / shard_path.name)
    for group, value in base.items():
        yield group, list(group_records(value, history[group]))


def build_groups():
    seen = set()
    total = size = 0
    incidents = defaultdict(list)
    for file in sorted((ROOT / "shootings").glob("*.json.gz")):
        for record in read(file):
            if record["group"]:
                incidents[record["group"]].append(record)
    for file in sorted((ROOT / "plots").glob("*.json.gz")):
        for group, records in groups_in(file):
            if group in seen:
                raise ValueError("Duplicate group")
            seen.add(group)
            total += len(records)
            size += write("groups/" + group, records, incidents[group])
    assert total == 498820
    # A predictable, valid response for every area lets the first parcel request
    # start while the geographic summary and aerial are still being downloaded.
    all_groups = {p.name.split(".")[0] for p in (ROOT / "areas/groups").glob("*.json.gz")}
    assert len(all_groups) == 2313 and seen <= all_groups
    assert incidents.keys() <= all_groups
    for group in all_groups - seen:
        assert not read(ROOT / "areas/groups" / (group + ".json.gz"))["total"]
        size += write("groups/" + group, [], incidents[group])
    print(f"{len(all_groups):,} block groups, {total:,} records, {size:,} bytes.", flush=True)


def build_ward(ward):
    meta = read(ROOT / "areas/wards" / f"{ward}.json.gz")
    taken = set()
    records = []
    size = total = number = 0
    for shard in meta["plotShards"]:
        for _, group in groups_in(ROOT / "plots" / f"{shard}.json.gz"):
            for record in group:
                r = record[0]
                if r[7] != ward:
                    continue
                assert r[0] not in taken
                taken.add(r[0])
                records.append(record)
                total += 1
                if len(records) == (OTHER_BATCH if number else FIRST_BATCH):
                    size += write(f"wards/{ward}/{number}", records)
                    records = []
                    number += 1
    if records:
        size += write(f"wards/{ward}/{number}", records)
        number += 1
    assert total == meta["total"]
    print(f"Ward {ward}: {total:,} plots in {number} batches, {size:,} bytes.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wards", type=int, nargs="+", choices=range(1, 51))
    parser.add_argument("--groups-only", action="store_true")
    args = parser.parse_args()
    if not args.wards:
        build_groups()
    if not args.groups_only:
        for number in args.wards or range(1, 51):
            build_ward(str(number))
