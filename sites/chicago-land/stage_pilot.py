"""Validate and stage the public pilot in DESTINATION/dist without touching its source.

Example: python sites/chicago-land/stage_pilot.py --destination tmp/chicago-land-host
Use --check-only to validate the source files without copying them.
"""
import argparse
from collections import Counter, defaultdict
import gzip
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import tempfile

from build_paper import References, local_reference


SOURCE = Path(__file__).resolve().parent / "dist"
UI = ("index.html", "atlas.css", "atlas.js", "cartography.js", "plot-years.js", "shooting-details.js",
      "shooting-details.css", "inspector.css", "ward-evidence.js", "ward-aerial.js", "ward-detail.js",
      "inspector.js", "evidence.js", "assets/mark.svg", "assets/chicago.webp", "assets/woodlawn.webp")
LAYERS = ("groups", "wards")
YEARS = list(range(2010, 2026))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(path):
    return json.loads((SOURCE / path).read_bytes())


def read_compressed(path):
    with gzip.open(SOURCE / path) as stream:
        return json.load(stream)


def paper_paths():
    from site_navigation import SLIDES_URL

    directory = SOURCE / "paper"
    page = directory / "index.html"
    refs = References()
    refs.feed(page.read_text(encoding="utf-8"))
    paths = {Path("paper/index.html")}
    for url in refs.urls:
        target = local_reference(url)
        if not target or target in {"../", "../paper/"}:
            continue
        if target in {"../atlas.html", "../site-nav.css", "../assets/mark.svg"}:
            paths.add(Path(target[3:]))
            continue
        if SLIDES_URL and target == "../" + SLIDES_URL:
            continue
        relative = (directory / target).resolve().relative_to(directory)
        require(relative.suffix.lower() in {".svg", ".css", ".pdf", ".png"}, f"Unexpected paper dependency: {target}")
        paths.add(Path("paper") / relative)
    require(Path("paper/replication/Paper.pdf") in paths, "Missing paper PDF link.")
    return paths


def media_exceptions(meta, key, ids):
    entries = meta[key]
    pairs = {(entry[0], entry[1]) for entry in entries}
    require(len(pairs) == len(entries), f"Duplicate imagery entries in {key}.")
    require(all(pid in ids and year in YEARS for pid, year in pairs), f"Unknown plot or year in {key}.")
    return pairs


def yearly_assets(overview, rows, media):
    paths = {Path("pilot/media/aerial-years.json"), Path("pilot/plot-years.json")}
    aerials = read("pilot/media/aerial-years.json")
    plots = read("pilot/plot-years.json")
    expected = {str(year) for year in YEARS}
    require(aerials["group"] == plots["group"] == overview["id"] and
            set(plots["years"]) == set(aerials["years"]) == expected, "Incomplete or mismatched annual map layers.")
    roster = [row[0] for row in rows]
    require(plots["plotIds"] == roster, "Annual geometry ID order differs from the base footprints.")
    w, s, e, n = overview["bounds"]
    receipts, references = set(), set()
    for year in YEARS:
        view = aerials["years"][str(year)]
        left, south, right, north = view["bounds"]
        require(left <= w < e <= right and south <= s < n <= north, f"Partial aerial coverage for {year}.")
        require(view["sourceTileCount"] > 0 and re.fullmatch(r"[0-9a-f]{64}", view["sourceSha256"]),
                f"Missing county imagery receipt for {year}.")
        receipts.add(view["sourceSha256"])
        for variant, suffix, digest in (("image", "", "sha256"), ("preview", "-preview", "previewSha256")):
            path = Path("pilot/media", f"group-{year}{suffix}.webp")
            require(view[variant] == path.as_posix() and hashlib.sha256((SOURCE / path).read_bytes()).hexdigest() == view[digest],
                    f"Annual {variant} does not match its release checksum for {year}.")
            paths.add(path)
        geometry = plots["years"][str(year)]
        require(all(0 <= i < len(rows) and 0 <= j < len(plots["shapes"]) for i,j in geometry["overrides"]),
                f"Invalid footprint override in {year}.")
        references.update((roster[i], year, source_year) for i, source_year in geometry["referenceYears"])
    require(len(receipts) == len(YEARS), "Multiple vintages use the same set of imagery tiles.")
    require(references == {tuple(item) for item in media["referenceRecords"]},
            "Annual geometry and plot evidence disagree on reference footprints.")
    return paths


def ward_aerial_paths(root, overview):
    manifest = root / "media/aerial-years.json"
    aerials = read(manifest)
    require(aerials["projection"] == "EPSG:3857" and set(aerials["years"]) == set(map(str, YEARS)),
            "Incomplete annual ward aerial coverage.")
    w,s,e,n = overview["bounds"]
    paths = {manifest}
    for year in YEARS:
        view = aerials["years"][str(year)]
        west,south,east,north = view["bounds"]
        require(west <= w < e <= east and south <= s < n <= north, f"Ward aerial extent missing in {year}.")
        for key,suffix,digest in (("image","","sha256"),("preview","-preview","previewSha256")):
            path = root / "media" / f"ward-{year}{suffix}.webp"
            require(path.as_posix() == view[key] and
                    hashlib.sha256((SOURCE/path).read_bytes()).hexdigest() == view[digest],
                    f"Ward {year} {key} image differs from its manifest.")
            paths.add(path)
    return paths


def ward_detail_paths(root):
    manifest = root / "detail/index.json"
    coverage_path = root / "detail/coverage.json"
    index = read(manifest)
    coverage = read(coverage_path)
    west,south,east,north = index["bounds3857"]
    require(all(math.isfinite(n) for n in (west,south,east,north)) and west<east and south<north
            and index["step"]>0 and index["tileSize"]==512, "Invalid ward detail tile grid.")
    require(index["urlTemplate"]=="ward27/detail/{year}/{key}.webp" and
            set(index["years"])==set(map(str,YEARS)), "Incomplete ward detail timeline.")
    require(all(index[key] == coverage[key] for key in ("bounds3857", "step", "tileSize", "urlTemplate"))
            and set(coverage["years"])==set(index["years"]), "Ward detail coverage grid or vintages disagree.")
    span = index["step"] * index["tileSize"]
    cols, rows = math.ceil((east-west)/span), math.ceil((north-south)/span)
    paths = {manifest, coverage_path}
    receipts = set()
    for year in YEARS:
        layer = index["years"][str(year)]
        tiles = layer["tiles"]
        require(tiles and set(tiles)==set(layer["sha256"]) and len(tiles)==len(set(tiles)),
                f"Ward detail tiles and checksums differ in {year}.")
        require(coverage["years"][str(year)] == tiles, f"Ward detail coverage tile roster differs in {year}.")
        require(layer["sourceTileCount"]>0 and re.fullmatch(r"[a-f0-9]{64}",layer["sourceSha256"]),
                f"Missing ward detail imagery provenance for {year}.")
        receipts.add(layer["sourceSha256"])
        size = 0
        for key in tiles:
            require(re.fullmatch(r"[0-9]+_[0-9]+",key), f"Invalid ward detail tile key for {year}.")
            col,row = map(int,key.split("_"))
            require(col<cols and row<rows, f"Ward tile {key} lies outside the declared grid for {year}.")
            path = root / "detail" / str(year) / (key+".webp")
            blob = (SOURCE/path).read_bytes()
            require(blob[:4]==b"RIFF" and blob[8:12]==b"WEBP" and
                    hashlib.sha256(blob).hexdigest()==layer["sha256"][key],
                    f"Ward {year} detail tile {key} differs from the release manifest.")
            size += len(blob)
            paths.add(path)
        require(size==layer["imageBytes"],f"Ward detail byte count mismatch in {year}.")
    require(len(receipts)==len(YEARS),"Multiple ward vintages have identical detail imagery receipts.")
    return paths


def ward_assets(city_ward):
    root = Path("ward27")
    assets = {root / filename for filename in ("overview.json.gz", "plots.json.gz", "plot-years.json.gz",
              "shootings.json.gz", "model-index.json")}
    overview = read(root / "overview.json")
    require(read_compressed(root / "overview.json.gz") == overview and
            read_compressed(root / "shootings.json.gz") == read(root / "shootings.json"),
            "Ward delivery files differ from their validated source.")
    rows = read_compressed(root / "plots.json.gz")["rows"]
    plots = read_compressed(root / "plot-years.json.gz")
    ids = [r[0] for r in rows]
    roster = {r[0]: r for r in rows}
    require(overview["id"] == city_ward["id"] == plots["group"] == "27", "Ward 27 geography mismatch.")
    require(overview["rings"] == city_ward["rings"], "City selection and ward aerial use different outlines.")
    require(len(rows) == len(roster) == overview["eligible"] == city_ward["total"] and ids == plots["plotIds"],
            "Annual ward footprints and the city map have different plot rosters.")
    require(all(re.fullmatch(r"plot_[a-f0-9]{20}", r[0]) and r[7] == "27" and r[10]
                and re.fullmatch(r"[RVBCNAYO]{16}",r[14]) and r[3] == r[14][-1] for r in rows),
            "Ward plot has an invalid geometry, location or model history.")
    require(sum(r[16] for r in rows) == overview["study"] == city_ward["study"] and
            overview["studyVacant"] == city_ward["studyVacant"] and
            overview["inventoryVacant"] == city_ward["vacant"], "City map and ward eligibility counts disagree.")
    counts = overview["years"]
    require([row["year"] for row in counts] == YEARS and set(plots["years"]) == set(map(str,YEARS)),
            "Incomplete ward summary or annual footprints.")
    reference_years = {}
    for i, row in enumerate(counts):
        require(dict(Counter(r[14][i] for r in rows)) == row["states"] and
                sum(r[16] for r in rows if r[14][i] == "V") == row["studyVacant"],
                f"Ward model counts disagree in {row['year']}.")
        geom = plots["years"][str(row["year"])]
        require(all(0 <= a < len(rows) and 0 <= b < len(plots["shapes"]) for a,b in geom["overrides"])
                and all(0 <= a < len(rows) and b in YEARS for a,b in geom["referenceYears"]),
                f"Invalid Ward 27 annual footprint for {row['year']}.")
        reference_years[row["year"]] = {ids[a]: b for a,b in geom["referenceYears"]}
    require(all(0<=i<len(rows) and arrival in YEARS and rows[i][14][arrival-2010]=="R"
                for i,arrival in plots["arrivals"]), "Invalid ward conversion dates.")
    cases = read(root / "shootings.json")
    annual = [r["shootings"] for r in counts]
    incidents = cases["incidents"]
    require(len({c["caseNumber"] for c in incidents}) == len(incidents) == cases["total"] == overview["shootings"] and
            [sum(c["year"] == year for c in incidents) for year in YEARS] == annual == cases["totals"] and
            annual[-1] == city_ward["shootings"], "Ward shooting counts disagree with the case roster.")
    require(all(c["caseNumber"] and c["label"] and c["total"] > 0 and
                all(type(c[k]) is int and c[k] >= 0 for k in ("fatal","nonfatal","unknown"))
                and c["total"] == sum(c[k] for k in ("fatal","nonfatal","unknown"))
                for c in incidents), "Incomplete Ward 27 case details.")

    assets.update(ward_aerial_paths(root, overview))
    assets.update(ward_detail_paths(root))

    shards = defaultdict(set)
    for pid in ids:
        shards[pid[5:7]].add(pid)
    for prefix, expected_ids in shards.items():
        path = root / "records" / f"{prefix}.json.gz"
        records = read_compressed(path)
        require(set(records) == expected_ids, f"Ward evidence roster mismatch in shard {prefix}.")
        for pid, record in records.items():
            r = roster[pid]
            annual_rows = record["years"]
            require(record["id"]==pid and record["group"]==r[17] and record["history"]==r[14]
                    and bool(record["paperCohort"])==bool(r[16])
                    and [y["year"] for y in annual_rows]==YEARS and "".join(y["state"] for y in annual_rows)==r[14],
                    f"Plot record and annual map disagree for {pid}.")
            require(all(len(crop)==5 and crop[0]<crop[2] and crop[1]<crop[3] and crop[4] for crop in record["crops"])
                    and all(isinstance(y["crop"],int) and 0<=y["crop"]<len(record["crops"])
                    and y["geometryYear"]==reference_years[y["year"]].get(pid,y["year"]) for y in annual_rows),
                    f"Invalid plot aerial crop in ward evidence for {pid}.")
        assets.add(path)
    model_index = read(root / "model-index.json")
    models = model_index["plots"]
    require(set(models) <= set(ids), "Ward model images include a plot outside the scored roster.")
    model_files = set()
    for pid, years in models.items():
        require(set(years) <= set(YEARS) and len(years)==len(set(years)), f"Invalid ward model image years for {pid}.")
        model_files.update(root / "models" / pid / f"{year}.jpg" for year in years)
    require(len(model_files) == model_index["verified"] and
            sum((SOURCE / path).stat().st_size for path in model_files) == model_index["bytes"],
            "Ward model crop release differs from the verified input manifest.")
    assets.update(model_files)
    return assets, dict(wardPlots=len(ids), wardPaperPlots=overview["study"], wardPlotYears=len(rows)*len(YEARS),
                        wardModelInputs=sum(map(len,models.values())), wardCases=len(incidents))


def public_files():
    overview = read("pilot/overview.json")
    rows = read("pilot/plots.json")["rows"]
    group = overview["id"]
    ids = {r[0] for r in rows}
    require(len(rows) == len(ids) == overview["eligible"], "Map has duplicate or missing eligible plots.")
    require(all(re.fullmatch(r"plot_[0-9a-f]{20}", i) for i in ids), "Invalid plot ID.")
    require(sum(int(r[16]) for r in rows) == overview["study"], "Fixed-cohort count disagrees with map.")
    paths = {Path(name) for name in UI}
    paths.update(paper_paths())
    for layer in LAYERS:
        path = Path("data", layer + ".json.gz")
        with gzip.open(SOURCE / path, "rt", encoding="utf8") as stream:
            areas = json.load(stream)["areas"]
        unique = {row["id"] for row in areas}
        require(areas and len(unique) == len(areas), f"Incomplete {layer} layer.")
        if layer == "groups":
            require(group in unique, "Pilot block group missing from Chicago overview.")
        if layer == "wards":
            require(unique == set(map(str,range(1,51))), "The city map must include all 50 wards.")
            ward_files, ward_summary = ward_assets(next(a for a in areas if a["id"]=="27"))
            paths.update(ward_files)
        paths.add(path)
    paths.update(Path("pilot", n) for n in ("overview.json", "plots.json", "shootings.json"))
    shootings = read("pilot/shootings.json")
    require(shootings["group"] == group and [shootings["firstYear"], shootings["lastYear"]] == [YEARS[0], YEARS[-1]],
            "Shooting overlay covers the wrong group or years.")
    counts = [location["counts"] for location in shootings["locations"]]
    require(all(len(row) == len(YEARS) and all(type(n) is int and n >= 0 for n in row) for row in counts),
            "Shooting marker has invalid annual counts.")
    annual = [sum(row[i] for row in counts) for i in range(len(YEARS))]
    require(shootings["totals"] == annual == [y["shootings"] for y in overview["years"]]
            and shootings["total"] == sum(annual) == overview["shootings"],
            "Shooting overlay does not reconcile with the study panel.")
    incidents = shootings["incidents"]
    require(len({row["caseNumber"] for row in incidents}) == len(incidents) == shootings["total"],
            "Case details do not match the incident roster.")
    west, south, east, north = overview["bounds"]
    require(all(row["caseNumber"] and row["label"] and west <= row["lon"] <= east and south <= row["lat"] <= north
                for row in incidents), "A shooting case is missing its identifier, reported block, or pilot coordinate.")
    require([sum(row["year"] == year for row in incidents) for year in YEARS] == annual and
            all(all(type(row[key]) is int and row[key] >= 0 for key in ("fatal", "nonfatal", "unknown")) and
                row["total"] > 0 and row["fatal"] + row["nonfatal"] + row["unknown"] == row["total"] for row in incidents),
            "Invalid yearly case or victim counts.")
    paths.update(Path("pilot/media", n) for n in ("group-2025.webp", "group-2025-preview.webp", "imagery.json"))
    media = read("pilot/media/imagery.json")
    paths.update(yearly_assets(overview, rows, media))
    require(media["group"] == group and media["plotCount"] == len(rows), "Imagery and map rosters disagree.")
    missing = media_exceptions(media, "missingRecords", ids)
    missing_model = media_exceptions(media, "missingModelRecords", ids)
    reference = media_exceptions(media, "referenceRecords", ids)
    available = len(ids) * len(YEARS)
    require(media["verifiedModelInputs"] == available - len(missing_model), "Model input count disagrees.")
    require(missing <= missing_model and not (missing & reference), "Inconsistent imagery exceptions.")
    for row in rows:
        pid = row[0]
        path = Path("pilot/records", pid + ".json")
        record = read(path)
        require(record["id"] == pid and str(record["group"]) == group, f"Wrong parcel record for {pid}.")
        require(record["history"] == row[14] and bool(record["paperCohort"]) == bool(row[16]),
                f"Model labels or eligibility disagree for {pid}.")
        require([y["year"] for y in record["years"]] == YEARS and
                "".join(y["state"] for y in record["years"]) == row[14],
                f"Incomplete or inconsistent annual records for {pid}.")
        paths.add(path)
        for year in YEARS:
            if (pid, year) not in missing:
                paths.add(Path("pilot/media/plots", pid, f"{year}.webp"))
            if (pid, year) not in missing_model:
                paths.add(Path("pilot/media/models", pid, f"{year}.jpg"))
    for path in paths:
        asset = SOURCE / path
        require(asset.resolve() == asset and asset.is_file() and asset.stat().st_size,
                f"Missing, empty or externally linked release asset: {path}")
    return sorted(paths, key=Path.as_posix), dict(
        group=group, plots=len(ids), paperPlots=overview["study"], plotYears=available,
        aerials=available - len(missing), missingAerials=len(missing),
        verifiedModelInputs=available - len(missing_model), missingModelInputs=len(missing_model),
        referenceFootprints=len(reference), **ward_summary)


def fingerprint(root, files):
    # Bind both content and its URL. The same public build yields the same digest
    # regardless of machine, path separator, creation time or directory order.
    digest = hashlib.sha256()
    total = 0
    for path in files:
        source = root / path
        with source.open("rb") as f:
            leaf = hashlib.file_digest(f, "sha256").digest()
        digest.update(path.as_posix().encode("utf-8") + b"\0" + leaf)
        total += source.stat().st_size
    return digest.hexdigest(), total


def stage(destination, files, digest):
    out = destination / "dist"
    require(out != SOURCE and not out.is_relative_to(SOURCE) and not SOURCE.is_relative_to(out),
            "Choose a staging destination separate from the source dist.")
    require(not out.is_symlink() and not out.is_junction(), "Staged dist must be a real directory.")
    if out.exists():
        # Never overwrite unrelated files in a caller's existing directory.
        existing = list(out.rglob("*"))
        require(all(not p.is_symlink() and not p.is_junction() for p in existing),
                "Existing output contains a link or junction.")
        known = set(files) | {Path("data/communities.json.gz")}
        # A new ward boundary or tighter image extent can retire formerly published tiles.
        previous_grid = out / "ward27/detail/index.json"
        if previous_grid.is_file():
            vintages = set(map(str, YEARS))
            for year, layer in json.loads(previous_grid.read_bytes())["years"].items():
                require(year in vintages, "Invalid vintage in the prior detail index.")
                for key in layer["tiles"]:
                    require(re.fullmatch(r"[0-9]+_[0-9]+", key), "Invalid tile in the prior detail index.")
                    known.add(Path("ward27/detail", year, key + ".webp"))
        require(all(p.relative_to(out) in known for p in existing if p.is_file()),
                "Existing dist contains files outside the pilot release. Choose a fresh staging destination.")
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".pilot-stage-", dir=destination) as temp:
        ready = Path(temp) / "ready"
        for path in files:
            (ready / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SOURCE / path, ready / path)
        require(fingerprint(ready, files)[0] == digest, "Staged files differ from validated source.")
        previous = Path(temp) / "previous"
        if out.exists():
            out.rename(previous)
        try:
            ready.rename(out)
        except OSError:
            if previous.exists():
                previous.rename(out)
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--destination", type=Path, help="Isolated hosting checkout; static assets are placed in dist/.")
    mode.add_argument("--check-only", action="store_true", help="Check all release files with no writes.")
    args = parser.parse_args()
    files, summary = public_files()
    digest, size = fingerprint(SOURCE, files)
    if args.destination:
        destination = args.destination.resolve()
        stage(destination, files, digest)
        summary["directory"] = str(destination / "dist")
    print(json.dumps(dict(**summary, files=len(files), bytes=size, sha256=digest), indent=2))


if __name__ == "__main__":
    main()
