"""One-time import of physical records and the generation-pinned aerial index."""
import json
import re
from pathlib import Path

import duckdb

from context_cloud_common import sha, atomic_json
from v13_population import BASE, RESEARCH, VINTAGES


def read(path):
    return json.loads(path.read_bytes())


def link(source, target, expected=None):
    """Single-volume import. Never duplicate a citywide archive or overwrite the source."""
    if expected and sha(source) != expected:
        raise ValueError(f"Wrong source digest for {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.hardlink_to(source)


def county(root, inputs):
    # Only reuse the pinned file lists and permit crosswalk. The old catalog's search,
    # plots, annual geometry, and labels describe a different population.
    original = root / RESEARCH / "plot_year_review_v1/catalog.duckdb"
    physical = root / RESEARCH / "physical_site_assessor_v1/site_assessor.duckdb"
    lock = read(root / RESEARCH / "site_state_v13/design/comparison.json")
    link(physical, inputs / "physical_assessor.duckdb", lock["physical_site_assessor_sha256"])
    with duckdb.connect(str(physical), read_only=True) as db:
        source = json.loads(db.sql("SELECT manifest FROM release").fetchone()[0])["inputs"]
    if sha(original) != source["catalog"]["sha256"]:
        raise ValueError("County record catalog changed since the physical assessor match")
    for name in ["links", "coverage", "dictionary"]:
        item = source[name]
        link(root / item["path"], inputs / "assessor" / Path(item["path"]).name, item["sha256"])
    counts = {}
    with duckdb.connect(str(inputs / "catalog.duckdb"), config={"threads": 2}) as db:
        db.execute("ATTACH '" + original.as_posix().replace("'", "''") + "' AS prior (READ_ONLY)")
        for name in ("addresses", "universe", "values", "characteristics", "assessor_permits", "city_permits"):
            sql = db.execute("SELECT sql FROM duckdb_views() WHERE database_name='prior' AND view_name=?",
                             [name]).fetchone()[0]
            files = [Path(s) for s in re.findall(r"'([^']+\.parquet)'", sql)]
            if not files or len(files) != len(set(files)):
                raise ValueError(f"Missing or duplicated county records for {name}")
            paths = []
            for file in files:
                relative = file.resolve().relative_to(root / "data/interim")
                if relative.parts[0] != name and not relative.parts[0].startswith(name + "_geo_supplement_"):
                    raise ValueError(f"Unexpected county feed: {relative}")
                target = inputs / "records" / relative
                link(file, target)
                paths.append(str(target))
            db.read_parquet(paths, union_by_name=True, hive_partitioning=False).create_view(name)
            counts[name] = len(paths)
        db.execute("CREATE TABLE permit_links AS SELECT * FROM prior.permit_links")
    return counts


def images(root, dest, total):
    broad = root / BASE
    inputs = dest / "inputs"
    paths = dest / "images"
    link(broad / "images/source_tiles.parquet", paths / "source_tiles.parquet")
    link(broad / "reference_footprints.parquet", inputs / "reference_footprints.parquet",
         read(broad / "REFERENCE_FOOTPRINTS_READY.json")["sha256"])
    for item in ("plots.parquet", "parcel_plot_crosswalk.parquet", "feature_contract.json",
                 "raw_source_scope.json", "ADMIN_READY.json", "ZONING_READY.json"):
        link(broad / item, inputs / "registry" / item)
    for year in VINTAGES:
        for file in (f"cmap/overlaps_{year}.parquet", f"targets/combined_overlaps_{year}.parquet"):
            link(broad / file, inputs / file)
    link(root / "config/cmap_review_codebook_v1.json", inputs / "cmap/codebook.json")
    geo = root / "data/raw/plot_review_geography_v1"
    for file in [geo / "manifest.json", *geo.glob("*_rows.json"), *geo.glob("*_metadata.json")]:
        link(file, inputs / "geography" / file.name)
    receipts = {item["year"]: item for item in read(broad / "IMAGES_READY.json")["years"]}
    zoning = {item["year"]: item for item in read(broad / "ZONING_READY.json")["years"]}
    with duckdb.connect(config={"threads": 2, "memory_limit": "720MB"}) as db:
        db.read_parquet(str(inputs / "plots.parquet")).create_view("wanted")
        for year in range(2010, 2026):
            image = f"images/committed_{year}.parquet"
            annual = f"annual/plots_{year}.parquet"
            zone = f"zoning/zoning_{year}.parquet"
            link(broad / image, dest / image, receipts[year]["sha256"])
            link(broad / annual, inputs / annual, read((broad / annual).with_suffix(".json"))["sha256"])
            link(broad / zone, inputs / zone, zoning[year]["sha256"])
            for file in (image, annual, zone):
                src = (broad / file).with_suffix(".json")
                link(src, (dest / image if file == image else inputs / file).with_suffix(".json"))
            n, unique, paired = db.execute("""
                SELECT count(*), count(DISTINCT i.plot_id), count(*) FILTER (
                    i.year = ? AND i.close_available AND i.wide_available AND
                    i.geometry_sha256 = a.geometry_sha256 AND i.image_id = a.image_id AND
                    length(i.close_image_sha256)=64 AND length(i.wide_image_sha256)=64 AND
                    i.close_generation IS NOT NULL AND i.wide_generation IS NOT NULL AND
                    i.close_member IS NOT NULL AND i.wide_member IS NOT NULL AND
                    i.close_archive_object IS NOT NULL AND i.wide_archive_object IS NOT NULL)
                FROM read_parquet(?) i JOIN read_parquet(?) a USING (plot_id, year)
                SEMI JOIN wanted USING (plot_id)
            """, [year, str(dest / image), str(inputs / annual)]).fetchone()
            if (n, unique, paired) != (total, total, total):
                raise ValueError(f"Incomplete paired image index for {year}: {(n, unique, paired)}")
            print(f"Verified image index and geometry {year}: {paired:,} pairs", flush=True)
    # Images already on the laptop are keyed by content. Only verified bytes enter
    # the shared cache. Future cache hits are also checked on every read.
    cached = 0
    for item in (root / "data/cache/treated_review_images").glob("*/*"):
        if item.is_file() and re.fullmatch("[0-9a-f]{64}", item.name) and sha(item) == item.name:
            link(item, paths / "cache" / item.name[:2] / item.name)
            cached += 1
    return dict(indexed_pairs=total * 16, indexed_images=total * 32, cached_files_at_import=cached,
                storage="Pinned GCS archive generations and SHA-256 members, local cache by SHA-256")


def tensors(root, inputs):
    source = root / RESEARCH / "site_state_v7_full_panel_v1/full_inputs.json"
    ready = read(root / RESEARCH / "site_state_v13/inputs/READY.json")
    if sha(source) != ready["tensor_manifest_sha256"]:
        raise ValueError("Unexpected tensor archive for V13")
    archive = read(source)
    official = read(root / "model/release/inputs.json")
    parts = archive["tensor_parts"]
    if (len(parts) != 128 or archive["panel_identity"] != official["panel_identity"]
            or archive["encoder"]["sha256"] != ready["encoder_sha256"]
            or archive["encoder"]["sha256"] != official["encoder"]["sha256"]):
        raise ValueError("Encoder or panel identity changed")
    for i, (remote, pinned) in enumerate(zip(parts, official["tensor_parts"], strict=True)):
        if (not remote["generation"] or not remote["uri"].endswith(f"/part_{i:03}.npz")
                or any(pinned[k] != remote[k] for k in ("sha256", "bytes"))):
            raise ValueError(f"Incorrect tensor archive part {i}")
    atomic_json(inputs / "tensors.json", {k: archive[k] for k in ("encoder", "tensor_parts", "panel_identity")})
    probes = root / BASE / "temporal_training/cmap-temporal-l4-20261029"
    digest = archive["encoder"]["sha256"]
    link(probes / "inference_probes" / f"{digest}_model.pt", inputs / "encoder.pt", digest)
    probe = probes / "training_probes" / (parts[0]["sha256"] + "_part_000.npz")
    if probe.is_file():
        link(probe, inputs / "tensors/part_000.npz", parts[0]["sha256"])
    return dict(parts=len(parts), bytes=sum(p["bytes"] for p in parts), encoder_sha256=digest,
                panel_identity=archive["panel_identity"])
