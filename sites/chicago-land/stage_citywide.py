"""Collect the public-facing website files for a citywide Firebase Hosting version."""
import argparse
import gzip
import json
import re
from pathlib import Path

from stage_pilot import SOURCE, fingerprint, paper_paths, require, stage
from site_navigation import SLIDES_URL


DESTINATION = SOURCE.parent / ".firebase-citywide"
UI = (
    "index.html", "landing.css", "atlas.html", "site-nav.css", "atlas.css", "atlas.js", "cartography.js", "plot-years.js",
    "landing.js", "switcher-review.js", "assets/switchers.json", "paper/replication/Switcher plots.html",
    "assets/residential-counts.json.gz", "assets/hamlin-2019.webp", "assets/hamlin-2020.webp", "assets/hamlin-2021.webp",
    "shooting-details.js", "shooting-details.css", "inspector.css", "inspector.js",
    "evidence.js", "city-evidence.js", "citywide-region.js", "city-aerial.js",
    "city-overview.js", "assets/mark.svg", "assets/chicago.webp", "assets/chicago-initial.webp",
    "assets/chicago-initial-wide.webp", "assets/chicago-groups.bin.gz", "assets/woodlawn.webp",
    "ward27/media/ward-2025-preview.webp", "parcel-map.js", "assets/aerial-grid.json",
    "assets/ward27-card.webp", "assets/woodlawn-card.webp", "assets/chicago-overview.webp",
    "citywide/evidence/codebook.json",
)
DATA_DIRS = ("geography", "areas", "plots", "footprints", "shootings")


def collect():
    files = set(map(Path, UI)) | paper_paths()
    for layer in ("groups", "wards"):
        directory = Path("assets/aerial-boundaries", layer)
        index = directory / "index.json"
        manifest = json.loads((SOURCE / index).read_bytes())
        require(manifest["version"] == 1 and manifest["chunks"], f"Missing {layer} aerial boundaries")
        files.add(index)
        files.update(directory / f"{i}.bin.gz" for i in range(len(manifest["chunks"])))
    if SLIDES_URL:
        require(re.fullmatch(r"slides/[A-Za-z0-9_-]+\.(?:html|pdf)", SLIDES_URL),
                "Use a self-contained HTML deck or PDF under slides/.")
        files.add(Path(SLIDES_URL))
    years = {str(y) for y in range(2010, 2026)}
    aerial_index = Path("citywide/aerial/index.json")
    manifest = json.loads((SOURCE / aerial_index).read_bytes())
    require(set(manifest["years"]) == years, "Aerial release must cover all sixteen years.")
    files.add(aerial_index)
    for year, record in manifest["years"].items():
        # The 2025 tiles are served directly. Earlier years share the range gateway.
        for field in ("preview", "tileIndex"):
            rel = Path(record[field])
            require(rel.as_posix().startswith(f"citywide/aerial/{year}/") and ".." not in rel.parts,
                    f"Unexpected {field} path for {year}")
            require((SOURCE / rel).is_file(), f"Missing Hosting {field} for {year}")
            files.add(rel)
        # Canonical tiles for the default year come straight from its archive.
        if year == "2025":
            tile_index = json.loads((SOURCE / record["tileIndex"]).read_bytes())
            for z in range(record["minZoom"], record["maxZoom"] + 1):
                for y, row in tile_index[str(z)].items():
                    files.update(Path("citywide/aerial", year, str(z), str(x), f"{int(y)}.webp") for x in row[::3])
    release = Path("citywide/geography-release.json")
    geo = json.loads((SOURCE / release).read_bytes())
    require((geo["firstYear"], geo["lastYear"]) == (2010, 2025), "Wrong geography vintages")
    require(geo["scoredPlots"] == 498820 and geo["paperPlots"] == 488506, "Unexpected plot roster")
    for layer, count in (("groups", geo["geographicBlockGroups"]), ("wards", geo["wards"])):
        overview = json.loads(gzip.decompress((SOURCE/"citywide/geography"/f"{layer}.json.gz").read_bytes()))
        ids = {str(a["id"]) for a in overview["areas"]}
        require(len(ids) == len(overview["areas"]) == count, f"Incomplete {layer} overview")
        for id_ in ids:
            path = SOURCE / "citywide/areas" / layer / f"{id_}.json.gz"
            area = json.loads(gzip.decompress(path.read_bytes()))
            require([r["year"] for r in area["years"]] == list(range(2010, 2026)), f"Missing years for {id_}")
            parcel_dir = Path("citywide/parcel-map", layer)
            image_dir = Path("citywide/aerial/first", layer)
            if layer == "groups":
                files.add(parcel_dir / (id_ + ".json.gz"))
                # Each sheet contains five dated frames. The last is the default 2025 photo.
                image_years = (2010, 2015, 2020, 2025)
            else:
                batches = 1 + (max(0, area["total"] - 160) + 1249) // 1250
                files.update(parcel_dir / id_ / f"{i}.json.gz" for i in range(batches))
                image_years = range(2010, 2026)
            files.update(image_dir / str(y) / (id_ + ".webp") for y in image_years)
            for shard in area["plotShards"]:
                require(all((SOURCE / "citywide" / dirname / f"{shard}.json.gz").is_file()
                            for dirname in ("plots", "footprints")), f"Missing plot data for {id_}")
            require(all((SOURCE/"citywide/shootings"/f"{s}.json.gz").is_file() for s in area["shootingShards"]),
                    f"Missing shooting data for {id_}")
    files.add(release)
    for name in DATA_DIRS:
        base = SOURCE / "citywide" / name
        paths = list(base.rglob("*.json.gz"))
        require(paths, f"Missing citywide {name} files")
        for path in paths:
            relative = path.relative_to(SOURCE)
            require(re.fullmatch(r"[A-Za-z0-9_./-]+", relative.as_posix()), "Unexpected data filename")
            files.add(relative)
    for path in files:
        target = (SOURCE / path).resolve(strict=True)
        require(target.is_relative_to(SOURCE) and not target.is_symlink(), f"Invalid release file {path}")
    return sorted(files, key=lambda p: p.as_posix())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    files = collect()
    digest, size = fingerprint(SOURCE, files)
    receipt = {"sha256": digest, "bytes": size, "files": len(files)}
    if not args.check_only:
        stage(DESTINATION, files, digest)
        (DESTINATION / "release.json").write_text(json.dumps(receipt), encoding="utf-8")
    print(json.dumps(receipt))


if __name__ == "__main__":
    main()
