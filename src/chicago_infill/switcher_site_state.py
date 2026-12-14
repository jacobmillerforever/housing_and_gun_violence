"""Use the original annual-card labeling service with a frozen set-aside roster."""
import io
import json
import logging
import shutil
import tempfile
from pathlib import Path

import duckdb
import pandas as pd
from PIL import Image, ImageChops, ImageFilter

from .plot_year_review import CMAP_VACANT_CODES, digest, now, rows
from .review_image_cache import ReviewImageCache
from .site_state_review import SiteStateService, SiteStateStore, write_json

STUDY_CMAP_YEARS = (2010, 2013, 2015, 2020, 2023)


def prepare_pass(root, output, queue, photos, ready):
    output.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        draft = Path(staging) / "pass"
        draft.mkdir()
        original = root / "data/annotations/plot_site_state_v1"
        for filename in ("rubric.json", "rubric.md"):
            shutil.copyfile(original / filename, draft / filename)
        roster = []
        for item in queue:
            plot = item["plot_id"]
            years = [y for y in range(2010, 2026) if (plot, y, "close") in photos]
            if len(years) != 16 or any((plot, y, v) not in photos for y in years for v in ("wide", "wide_mask")):
                raise ValueError(f"Incomplete annual image roster for {plot}")
            roster.append(dict(plot_id=plot, address=item["address"], member_pins=item["member_pins"],
                               available_years=years, display_order=item["queue_rank"], review_note=item.get("review_note")))
        write_json(draft / "roster.json", roster)
        write_json(draft / "bundle.json", {k: ready[k] for k in ("queue_sha256", "images_sha256")})
        files = ("rubric.json", "rubric.md", "roster.json", "bundle.json")
        write_json(draft / "pass.json", dict(
            pass_id="switcher-annual-cards-v1", original_labels_prefilled=False, queue_title="Set-aside plots",
            plots=len(roster), available_images=sum(len(r["available_years"]) for r in roster),
            created_at_utc=now(), annotation_purpose="site_state", model_scores_shown=False,
            bundle_sha256=digest(draft / "bundle.json"), artifacts={f: digest(draft / f) for f in files}))
        try:
            draft.rename(output)
        except FileExistsError:
            if not (output / "pass.json").is_file():
                raise


def v12_predictions(root, ids):
    directory = root / "output/site-state-v12"
    verified = json.loads((directory / "SCORES_VERIFIED.json").read_bytes())
    path = directory / "parcel_histories_2010_2025.parquet"
    if (verified["version"] != "V12" or (verified["first_year"], verified["last_year"]) != (2010, 2025)
            or digest(path) != verified["histories_sha256"]):
        raise ValueError("The annual histories do not match the verified V12 release")
    rows = pd.read_parquet(path, columns=["plot_id", "replacement_history"], filters=[("plot_id", "in", list(ids))])
    if (not rows.plot_id.is_unique or set(rows.plot_id) != ids
            or not rows.replacement_history.str.fullmatch("[RNBCAYOV]{16}").all()):
        raise ValueError("Missing or invalid V12 annual predictions for the set-aside queue")
    return {
        (plot, year): dict(version="V12", code=code, model_sha256=verified["model_sha256"],
                           histories_sha256=verified["histories_sha256"])
        for plot, history in rows.itertuples(index=False, name=None)
        for year, code in enumerate(history, start=2010)
    }


def parcel_outline(content):
    with Image.open(io.BytesIO(content)) as source:
        mask = source.convert("L").point(lambda x: 255 if x else 0)
    inside = mask.filter(ImageFilter.MinFilter(3))
    border = Image.new("RGBA", mask.size, "#293021")
    border.putalpha(ImageChops.subtract(mask.filter(ImageFilter.MaxFilter(5)), inside))
    highlight = Image.new("RGBA", mask.size, "#ffee65")
    highlight.putalpha(ImageChops.subtract(mask, inside))
    border.alpha_composite(highlight)
    buffer = io.BytesIO()
    border.save(buffer, format="PNG")
    return buffer.getvalue()


class SwitcherImages:
    def __init__(self, directory, catalog, photos, roster, cache, predictions):
        self.directory = directory
        self.ids = {r["plot_id"] for r in roster}
        self.excluded_ids = catalog.population.excluded_ids if catalog.population else set()
        self.cache = cache
        self.photos = photos
        self.images = {}
        for r in roster:
            for year in r["available_years"]:
                key = r["plot_id"], year
                self.images[f"{key[0]}_{year}"] = dict(photos[(*key, "wide")], visible_prediction=predictions[key],
                                                       mask_sha256=photos[(*key, "wide_mask")]["sha256"])

    def image(self, image_id, view="model"):
        primary = self.images.get(image_id)
        if not primary or view not in ("model", "context", "mask", "outline"):
            raise ValueError("Unknown set-aside image or view")
        if view in ("model", "context"):
            photo = primary
        else:
            photo = self.photos[primary["plot_id"], primary["year"], "wide_mask"]
        content = self.cache.read(photo)
        if view == "outline":
            return parcel_outline(content), "image/png"
        return content, "image/png" if view == "mask" else "image/jpeg"


def physical_site_records(root, ids):
    path = root / "data/interim/research/physical_site_assessor_v1/site_assessor.duckdb"
    if not path.is_file():
        logging.warning("Physical-site assessor data unavailable. Build with scripts/build_physical_site_assessor.py")
        return {}, None
    with duckdb.connect(str(path), read_only=True) as con:
        params = [sorted(ids)]
        years = rows(con, "SELECT * FROM site_year WHERE plot_id IN (SELECT unnest(?))", params)
        records = {(r["plot_id"], r["year"]): dict(r, parcels=[]) for r in years}
        descriptions = dict(con.execute("SELECT code,description FROM assessor_classes").fetchall())
        pins = rows(con, """SELECT * FROM site_pin_year WHERE plot_id IN (SELECT unnest(?))
                            ORDER BY plot_id,year,former_share DESC,pin10""", params)
        for p in pins:
            p["classes"] = [dict(code=code, description=descriptions.get(code)) for code in (p["class_codes"] or "").split("|") if code]
            records[p["plot_id"], p["year"]]["parcels"].append(p)
        method = json.loads(con.execute("SELECT manifest FROM release").fetchone()[0])["method"]
    source = dict(path=path.relative_to(root).as_posix(), sha256=digest(path), method=method)
    return records, source


def study_cmap_records(root, ids):
    """Read the study's same-year intersections for each plot in the labeling pass."""
    sample = root / "data/interim/research/cmap_training_sample_v1"
    names = json.loads((root / "config/cmap_review_codebook_v1.json").read_bytes())["codes"]
    records = {}
    with duckdb.connect() as con:
        for year in STUDY_CMAP_YEARS:
            annual = sample / f"annual/plots_{year}.parquet"
            single = sample / f"cmap/overlaps_{year}.parquet"
            combined = sample / f"targets/combined_overlaps_{year}.parquet"
            sources = {p: dict(source=p.relative_to(root).as_posix(), source_sha256=digest(p))
                       for p in (single, combined)}
            matches = con.execute("""
                WITH plots AS (
                    SELECT plot_id, pin10, member_count, dated_geometry_available
                    FROM read_parquet(?) WHERE plot_id IN (SELECT unnest(?))
                ), uses AS (
                    SELECT p.plot_id, o.code, o.share, o.source_object_ids AS refs
                    FROM plots p JOIN read_parquet(?) o USING (pin10)
                    WHERE p.member_count = 1 AND p.dated_geometry_available
                    UNION ALL
                    SELECT p.plot_id, o.code, o.share, o.source_rows
                    FROM plots p JOIN read_parquet(?) o USING (plot_id)
                    WHERE p.member_count > 1 AND p.dated_geometry_available
                )
                SELECT plot_id, p.member_count, p.dated_geometry_available, u.code, u.share, u.refs
                FROM plots p LEFT JOIN uses u USING (plot_id)
                ORDER BY plot_id, u.share DESC, u.code
            """, [str(annual), sorted(ids), str(single), str(combined)]).fetchall()
            for pid, count, dated, code, share, refs in matches:
                key = pid, year
                if key not in records:
                    records[key] = dict(inventory_year=year, land_uses=[],
                                        status="no_spatial_match" if dated else "plot_geometry_unavailable",
                                        **sources[single if count == 1 else combined])
                if code is not None and share > 0:
                    records[key]["status"] = "observed"
                    records[key]["land_uses"].append(dict(
                        code=code, name=names.get(code, ["Land use"])[0], share=share,
                        source_key="OBJECTID" if count == 1 else "source row", refs=refs))

    for record in records.values():
        uses = record["land_uses"]
        vacant = [u for u in uses if u["code"] in CMAP_VACANT_CODES]
        observed = record["status"] == "observed"
        total = sum(u["share"] for u in uses)
        known = sum(u["share"] for u in uses if u["code"] != "9999")
        record.update(vacant_presence=bool(vacant) if observed else None,
                      vacant_share=min(1.0, sum(u["share"] for u in vacant)) if observed else None,
                      residential_vacant_share=sum(u["share"] for u in vacant if u["code"] == "4110") if observed else None,
                      codes=[u["code"] for u in vacant], features=[
                          {("object_id" if u["source_key"] == "OBJECTID" else "source_row"): ref, "code": u["code"]}
                          for u in vacant for ref in u["refs"].split(",")],
                      known_share=known, conflicting_overlap=total > 1.001)
    return records


class SwitcherCatalog:
    def __init__(self, catalog, bundle, roster, physical_records, physical_source, cmap_records):
        self.catalog = catalog
        self.bundle = bundle
        self.roster = {r["plot_id"]: r for r in roster}
        self.physical_records = physical_records
        self.physical_source = physical_source
        self.cmap_records = cmap_records

    def evidence(self, identity):
        item = self.roster[identity]
        fallback = dict(plot_id=identity, member_pins=item["member_pins"], address=item["address"],
                        member_count=len(item["member_pins"]))
        value = self.catalog.evidence(identity, roster_plot=fallback)
        for row in value["years"]:
            image_id = f"{identity}_{row['year']}"
            photo = self.bundle.images[image_id]
            annual = row.get("annual") or dict(year=row["year"], image_id=image_id,
                                                imagery_date_precision="service_year_only")
            if annual["image_id"] != image_id:
                raise ValueError("Image identity differs from the annual catalog")
            cmap = self.cmap_records.get((identity, row["year"]))
            if cmap is None:
                # The study has five inventory years. An aerial alone is not an inventory.
                status = "plot_geometry_unavailable" if row["year"] in STUDY_CMAP_YEARS else "no_inventory_year"
                cmap = dict(inventory_year=row["year"], status=status, vacant_presence=None, vacant_share=None,
                            residential_vacant_share=None, codes=[], features=[])
            row["cmap"] = annual["cmap"] = cmap
            row.update(annual=annual, image_status="available", image_sha256=photo["sha256"],
                       image_provenance=photo, visible_prediction=photo["visible_prediction"],
                       annotation_target="displayed_image")
            physical = self.physical_records.get((identity, row["year"]))
            if physical is not None:
                row["physical_site_assessor"] = physical
        if any("physical_site_assessor" in row for row in value["years"]):
            value["source_versions"] = {**value["source_versions"], "physical_site_assessor": [self.physical_source]}
        return value


def open_section(catalog, queue_dir, output):
    root = Path(catalog.metadata["source_root"]).resolve()
    ready = json.loads((queue_dir / "READY.json").read_bytes())
    for name, key in (("queue.json", "queue_sha256"), ("images.parquet", "images_sha256")):
        if digest(queue_dir / name) != ready[key]:
            raise ValueError("Set-aside input changed: " + name)
    queue = json.loads((queue_dir / "queue.json").read_bytes())
    rows = pd.read_parquet(queue_dir / "images.parquet").to_dict("records")
    photos = {(r["plot_id"], r["year"], r["view"]): r for r in rows}
    if not (output / "pass.json").exists():
        prepare_pass(root, output, queue, photos, ready)
    store = SiteStateStore(output, catalog.metadata)
    if store.manifest["pass_id"] != "switcher-annual-cards-v1":
        raise ValueError("Choose the dedicated annual-card pass for the set-aside plots")
    if json.loads((output / "bundle.json").read_bytes()) != {k: ready[k] for k in ("queue_sha256", "images_sha256")}:
        raise ValueError("The saved pass belongs to a different queue")
    cache = ReviewImageCache(root / "data/site-state/v13/images/cache")
    bundle = SwitcherImages(output, catalog, photos, store.roster, cache, v12_predictions(root, store.ids))
    physical, source = physical_site_records(root, store.ids)
    cmap = study_cmap_records(root, store.ids)
    return SiteStateService(SwitcherCatalog(catalog, bundle, store.roster, physical, source, cmap), store)
