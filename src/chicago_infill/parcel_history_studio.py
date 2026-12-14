"""Read-only parcel histories and portable presentation exports, 2010–2025."""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import base64
import gzip
import hashlib
import html
import io
import json
import math
import re
import secrets
import threading

import duckdb
import pyarrow.parquet as pq
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from .assessor_class_descriptions import describe_class
from .plot_year_review import ReviewCatalog, canonical, digest, rows
from .review_image_cache import ReviewImageCache

YEARS = list(range(2010, 2026))
DEFAULT_MODELS = ["image_binary", "initial_site", "cmap_model", "v7"]
PARKING_PLOT = "plot_d65cf454440e8f861818"
STATES = dict(R="Housing", N="Nonresidential building", B="Building, use unknown",
              C="Construction / demolition", A="Accessory structure", Y="Side yard",
              O="Other active open land", V="Unused vacant land", **{"?": "Unscored"})
COLORS = dict(R="#3d806d", N="#6461a0", B="#898392", C="#d69239", A="#a87651",
              Y="#8eaa58", O="#4e8ba5", V="#c36154", **{"?": "#dddcd6"})
METHOD = [
    "Assessor classes are same-year administrative labels, not observations of physical condition.",
    "CMAP is shown only at recorded inventory years; intervening years are not filled.",
    "Permits are linked by PIN and issue year. No matched record does not establish no activity; issuance does not establish completion.",
    "Model rows are saved predictions, not ground truth. Different versions may have different training samples and eligibility rules.",
    "Aerial service years do not establish exact construction or demolition dates. An unknown acquisition date stays unknown.",
]


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def compact_records(annual):
    """Preserve distinct classes, PINs and source feeds; never carry a label forward."""
    classes = []
    seen = set()
    for source in ("universe", "characteristics"):
        for row in annual.get(source, []):
            code = str(row.get("class") or "").strip()
            key = (source, row.get("pin"), code)
            if code and key not in seen:
                seen.add(key)
                classes.append(dict(code=code, description=describe_class(code)["description"],
                                    source=source, pin=row.get("pin")))
    permits = []
    for source, date, number in (("city", "issue_date", "permit_"),
                                 ("assessor", "date_issued", "permit_number")):
        for row in annual.get(source + "_permits", []):
            permits.append(dict(source=source, number=str(row.get(number) or row.get("id") or "Unnumbered"),
                date=row.get(date), kind=row.get("permit_type") or row.get("job_code_primary") or "Permit",
                description=row.get("work_description") or "Description not recorded",
                status=row.get("permit_status") or row.get("status"),
                pin_list=row.get("pin_list") or row.get("pin"),
                raw_file=row.get("_raw_file"), source_row=row.get("_source_row")))
    annual_source = annual.get("annual") or {}
    return dict(year=int(annual["year"]), classes=classes, permits=permits,
                acquisition_date=annual_source.get("imagery_acquisition_date"),
                date_precision=annual_source.get("imagery_date_precision") or "unknown",
                geometry_year=annual_source.get("geometry_year"))


def cmap_observation(record, year, codebook=None):
    """A zero-filled unmatched join is missing evidence, never a non-vacant observation."""
    if record is None:
        return dict(status="inventory_not_available" if year in (2010, 2013, 2015, 2018, 2020, 2023)
                    else "no_inventory_year")
    coverage = record.get("coverage_share")
    known = (coverage or 0) - (record.get("unknown_share") or 0)
    status = "observed"
    if coverage is None or coverage<=0:
        status = "no_spatial_match"
    elif known<.99 or coverage>1.001:
        status = "incomplete_spatial_match"
    return {**record, "status":status,
            "major_description":(codebook or {}).get(str(record.get("major_code")), ["Description unavailable"])[0]}


def model_specs(root):
    """Explicit adapters to frozen outputs; never use human-overlaid effective histories."""
    specs = [
        dict(id="image_binary", label="Vacancy image model", subtitle="Original binary · vacancy %", kind="binary",
             note="Original uncalibrated image vacancy score. At 50% or above: vacant; below 50%: not vacant, which does not imply housing.",
             path="output/residential-plots-v1/plot_year_scores.parquet", column="p_vacant", receipt="output/residential-plots-v1/COMPLETE.json", scope="Original image panel"),
        dict(id="binary_tabular", label="Vacancy + records", subtitle="Binary model · calibrated %", kind="binary",
             note="Pre-site-state binary model combining image scores with administrative predictors. Uses the saved calibrated probability, not a new fit.",
             path="output/vacancy-tabular-v1/plot_year_vacancy_scores.parquet", column="p_vacant_tabular", receipt="output/vacancy-tabular-v1/READY.json", scope="Original binary tabular panel"),
        dict(id="initial_site", label="Initial site-state model", subtitle="First eight-state classifier", kind="state",
             note="The original October 20 eight-state model, before image embeddings and the CMAP-transfer experiment.",
             path="archive/project-history/output/site-state-tabular-v1/plot_year_site_state_scores.parquet", column="predicted_state", receipt="archive/project-history/output/site-state-tabular-v1/READY.json", scope="Original site-state panel"),
        dict(id="image_features", label="Richer image features", subtitle="Site states + image embeddings", kind="state",
             note="The initial site-state model extended with reduced features from the original image network.",
             path="archive/project-history/output/site-state-embeddings-v1/plot_year_site_state_scores.parquet", column="predicted_state", receipt="archive/project-history/output/site-state-embeddings-v1/READY.json", scope="Original embeddings panel"),
        dict(id="cmap_model", label="CMAP land-use model", subtitle="CMAP as the predicted outcome", kind="cmap",
             note="Raw model_cmap_target predictions in CMAP's native land-use categories. Never substitutes observed inventory labels from the combined final panel, and never equates residential land use with a visible house.",
             path="output/cmap-temporal-review-v1/annual_panel.parquet", column="model_cmap_target",
             receipt="data/interim/research/cmap_training_sample_v1/temporal_training/cmap-temporal-l4-20261029/COMPLETE_VERIFIED.json", scope="CMAP-defined study panel"),
    ]
    shared = "archive/project-history/output/site-state-cmap-full-panel-v1"
    for key, label, note in [
        ("baseline", "Old features · v1", "Original administrative and image features, retrained for the matched CMAP-transfer experiment; not the initial site-state fit."),
        ("addition", "CMAP features added · v1", "Old features plus 192 CMAP-trained image features."),
        ("replacement", "CMAP features replaced · v1", "Prior image and score features replaced by 192 CMAP-trained image features."),
    ]:
        specs.append(dict(id=key, label=label, subtitle="Return to human site states", kind="state", note=note, path=shared+"/parcel_treatment_histories.parquet",
                          column=key+"_history", receipt=shared+"/FULL_PANEL_COMPLETE.json", model_key=key,
                          scope="Full panel; original eligibility"))
    specs.append(dict(id="v2", label="More reviewed labels · v2", subtitle="CMAP replacement refit", kind="state",
        note="Replacement branch refitted with additional reviewed labels; saved selected side-yard penalty is zero.",
        path="archive/project-history/output/site-state-replacement-full-v2/parcel_treatment_histories.parquet", column="replacement_history",
        receipt="archive/project-history/output/site-state-replacement-full-v2/FULL_PANEL_COMPLETE.json", model_key="replacement", scope="Full panel; original eligibility"))
    specs.append(dict(id="close_v3", label="Close-image features · v3", subtitle="512 close-image features", kind="state", note="Replacement model with close-crop features (512 dimensions).",
        path="archive/project-history/output/site-state-close-full-v3/parcel_treatment_histories.parquet", column="replacement_history",
        receipt="archive/project-history/output/site-state-close-full-v3/FULL_PANEL_COMPLETE.json", model_key="replacement",
        scope="Full panel; original eligibility"))
    names = {4:("Sequence penalties · v4", "Tested temporal consistency"),
             5:("Calibration revision · v5", "Training-only calibration"),
             6:("Expanded labels · v6", "More reviewed histories"),
             7:("Current approach · v7", "Targeted history review")}
    for version in range(4, 8):
        folder = f"archive/project-history/output/site-state-temporal-v{version}"
        full = (root / folder / "full_panel/parcel_treatment_histories.parquet").exists()
        specs.append(dict(id=f"v{version}", label=names[version][0], subtitle=names[version][1], kind="state", current=version==7,
            note="Saved refit predictions; decoder penalties are recorded below. Zero penalties mean no temporal smoothing.",
            path=folder+("/full_panel/parcel_treatment_histories.parquet" if full else "/refit_combined_labeled_plot_histories.parquet"),
            column="replacement_history" if full else "predicted_state", receipt=folder+"/MODEL_LOCKED.json",
            choices=folder+"/ALL_CHOICES_LOCKED.json", scope="Full panel" if full else "Labeled-parcel histories only; may include training parcels"))
    for model_id, folder in [("v10", "archive/project-history/output/homework-v10"), ("v12", "output/site-state-v12")]:
        specs.append(dict(id=model_id, label=f"Site-state model · {model_id.upper()}",
            subtitle="Annual physical land use", kind="state", scope="Fixed 2010 residential cohort",
            note="Frozen, citywide plot history used for the block-group analysis.",
            path=folder+"/parcel_histories_2010_2025.parquet", column="replacement_history",
            receipt=folder+"/SCORES_VERIFIED.json"))
    available = []
    for spec in specs:
        path = root / spec["path"]
        if not path.is_file():
            continue
        receipt = root / spec["receipt"]
        info = read_json(receipt) if receipt.exists() else {}
        spec["model_sha256"] = info.get("model_sha256") or info.get("models", {}).get(spec.get("model_key"))
        if not spec["model_sha256"] and isinstance(info.get("retained_model"), dict):
            spec["model_sha256"] = info["retained_model"].get("sha256")
        spec["receipt_sha256"] = digest(receipt) if receipt.exists() else None
        spec["prediction_file_sha256"] = digest(path)
        if spec.get("choices") and (root/spec["choices"]).exists():
            spec["decoder"] = read_json(root/spec["choices"]).get("selected")
        available.append(spec)
    if any(model["id"] == "v12" for model in available):
        for model in available:
            model["current"] = model["id"] == "v12"
            if model["id"] == "v7":
                model["label"] = "Targeted review · v7"
            if model["id"] == "v12":
                model["label"] = "Paper model · V12"
    return available


class HistoryStudio:
    def __init__(self, root, *, cloud_factory=None, export_directory=None):
        self._setup(root, cloud_factory, export_directory, Path(root) / "data/cache/treated_review_images")
        self.catalog_path = self.root / "data/interim/research/plot_year_review_v1/catalog.duckdb"
        self.research = self.root / "data/interim/research"
        self.specs = model_specs(self.root)
        self.evidence_index = {}
        archived = self.root / "archive/project-history/data/interim/research"
        # Preserve the historical precedence of evidence for plots reviewed more than once.
        for directory in (
            archived / "any_gain_extra_review100_v1",
            self.research / "assessor_class390_review50",
            archived / "cmap_transition_review_v1",
            archived / "hard_case_review200_v1",
            archived / "replacement_review_v2",
            self.research / "rvr_label_review100_v1",
            archived / "temporal_review_v5_balanced100",
            archived / "temporal_review_v5_pool",
            archived / "temporal_review_v5_with_older_buildings",
            self.research / "treated_more100_batch1",
            self.research / "v11_conversion_cluster_review",
            archived / "v7_holdout_review200_v1",
        ):
            manifest = directory / "EVIDENCE_READY.json"
            if not manifest.is_file():
                continue
            info = read_json(manifest)
            for plot, entry in info.get("parcels", {}).items():
                self.evidence_index[plot] = (manifest.parent, entry)
        self.geography = None
        self.raw_catalog = None

    def _setup(self, root, cloud_factory, export_directory, cache_directory, codebook=None):
        self.root = Path(root).resolve()
        self.export_directory = (Path(export_directory).resolve() if export_directory is not None
                                 else self.root / "output/parcel-history-studio")
        self.codebook = read_json(codebook or self.root/"config/cmap_review_codebook_v1.json")["codes"]
        self.cache = ReviewImageCache(cache_directory, cloud_factory=cloud_factory)
        self.lock = threading.RLock()
        self.histories = OrderedDict()
        self.image_rows = OrderedDict()
        self.jobs = {}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="history-export")
        self.token = secrets.token_hex(24)

    @contextmanager
    def connect(self):
        con = duckdb.connect(str(self.catalog_path), read_only=True,
                             config={"threads": 2, "memory_limit": "768MB"})
        try:
            yield con
        finally:
            con.close()

    def search(self, query="", offset=0):
        query = query.strip()[:120]
        digits = re.sub(r"[-\s]", "", query)
        if digits.isdigit() and len(digits) == 14:
            digits = digits[:10]
        with self.connect() as con:
            result = rows(con, """SELECT plot_id,address,member_pins,member_count FROM search_index
                WHERE (?='' OR contains(lower(address),lower(?)) OR contains(plot_id,?) OR contains(member_pins,?))
                ORDER BY CASE WHEN member_pins=? THEN 0 ELSE 1 END, address,plot_id LIMIT 26 OFFSET ?""",
                [query, query, query, digits, digits, max(0, offset)])
        return dict(items=result[:25], has_more=len(result)>25, offset=offset)

    def evidence(self, plot):
        if not re.fullmatch(r"plot_[a-f0-9]{20}", plot):
            raise ValueError("Choose a parcel from the search results")
        if plot in self.evidence_index:
            directory, entry = self.evidence_index[plot]
            path = (directory/"evidence"/entry["file"]).resolve()
            if not path.is_relative_to(directory.resolve()) or digest(path) != entry["sha256"]:
                raise ValueError("Saved administrative evidence failed verification")
            with gzip.open(path, "rt", encoding="utf-8") as stream:
                return json.load(stream)
        # Slow path supports the complete catalog, outside the hand-review queues.
        with self.lock:
            if self.raw_catalog is None:
                self.raw_catalog = ReviewCatalog(self.catalog_path, use_bundle=False)
            return self.raw_catalog.evidence(plot)

    def models(self, plot):
        result = []
        for spec in self.specs:
            columns = ["plot_id", spec["column"]]
            if not spec["column"].endswith("_history"):
                columns.append("year")
            table = pq.read_table(self.root/spec["path"], columns=columns, filters=[("plot_id", "==", plot)])
            records = table.to_pylist()
            history = ["?"] * 16
            values = [None] * 16
            if spec["column"].endswith("_history") and records:
                if len(records) != 1:
                    raise ValueError("Duplicate model history")
                saved = records[0][spec["column"]]
                if saved is not None:
                    if len(saved) != 16:
                        raise ValueError("Model history does not cover the 16-year window")
                    history = [c if c in STATES else "?" for c in saved]
            else:
                seen = set()
                for record in records:
                    year = int(record["year"])
                    if year in seen:
                        raise ValueError("Duplicate model year")
                    seen.add(year)
                    if year in YEARS:
                        value = record[spec["column"]]
                        kind = spec.get("kind", "state")
                        if value is None or (isinstance(value, float) and not math.isfinite(value)):
                            continue
                        if kind == "binary":
                            if not 0 <= float(value) <= 1:
                                raise ValueError("Binary vacancy probability outside [0, 1]")
                            values[year-2010] = float(value)
                            history[year-2010] = "1" if value >= .5 else "0"
                        elif kind == "cmap":
                            history[year-2010] = str(value)
                        else:
                            history[year-2010] = value if value in STATES else "?"
            labels = {k:v[0] for k,v in self.codebook.items()} if spec.get("kind") == "cmap" else {}
            result.append({**spec, "history": history, "values": values, "labels": labels,
                           "available_years": sum(c != "?" for c in history),
                           "status": "recorded" if records else "parcel_not_in_saved_output"})
        return result

    def image_records(self, plot):
        sources = [self.research/f"cmap_training_sample_v1/images/committed_{y}.parquet" for y in YEARS]
        sources.append(self.root/"archive/project-history/output/site-state-cmap-full-panel-v1/extension_verified_images.parquet")
        for path in sources:
            if not path.exists():
                continue
            for record in pq.read_table(path, filters=[("plot_id", "==", plot)]).to_pylist():
                yield path, record

    def images(self, plot):
        with self.lock:
            if plot in self.image_rows:
                return self.image_rows[plot]
        result = {}
        for path, record in self.image_records(plot):
            year = int(record["year"])
            for view in ("close", "wide"):
                if not record.get(view+"_available"):
                    continue
                item = dict(bucket=record[view+"_bucket"], object=record[view+"_archive_object"],
                    generation=str(record[view+"_generation"]), member=record[view+"_member"],
                    sha256=record[view+"_image_sha256"], manifest=str(path.relative_to(self.root)),
                    geometry_year=record.get("geometry_year"), geometry_basis=record.get("image_geometry_basis"))
                key = (year, view)
                if key in result and result[key]["sha256"] != item["sha256"]:
                    raise ValueError("Conflicting saved imagery for this parcel-year")
                result[key] = item
                if record.get(view+"_mask_sha256") and record.get(view+"_mask_member"):
                    result[(year, view+"_mask")] = {**item, "member": record[view+"_mask_member"],
                                                     "sha256": record[view+"_mask_sha256"]}
        with self.lock:
            self.image_rows[plot] = result
            while len(self.image_rows)>12:
                self.image_rows.popitem(last=False)
        return result

    def observations(self, plot):
        source = self.research/"site_state_temporal_v6/full_cmap_observations.parquet"
        records = pq.read_table(source, filters=[("plot_id", "==", plot)]).to_pylist() if source.exists() else []
        return source, {int(r["year"]): r for r in records}

    def history(self, plot):
        with self.lock:
            if plot in self.histories:
                return self.histories[plot]
        evidence = self.evidence(plot)
        identity = dict(evidence["plot"])
        if not identity.get("geography"):
            from .plot_review_geography import PlotReferenceGeography
            with self.lock:
                if self.geography is None:
                    self.geography = PlotReferenceGeography(self.root)
                identity["geography"] = self.geography.lookup(plot)
        community = [m["name"].title() for layer in identity["geography"].get("layers", [])
                     if layer["kind"] == "community" for m in layer["matches"]]
        identity["community_area"] = " / ".join(community) or "Community area unavailable"
        identity["address"] = identity.get("address") or "Address not recorded"
        pins = identity.get("member_pins", [])
        identity["member_pins"] = pins.split(" | ") if isinstance(pins, str) else list(pins)
        source, observations = self.observations(plot)
        images = self.images(plot)
        annual = {int(r["year"]): r for r in evidence["years"]}
        timeline = []
        for year in YEARS:
            item = compact_records(annual.get(year, {"year": year}))
            for key in ("human_label", "physical_site_assessor"):
                if key in annual.get(year, {}):
                    item[key] = annual[year][key]
            item["classes"].extend(item.get("physical_site_assessor", {}).get("classes", []))
            observation = observations.get(year)
            item["cmap"] = cmap_observation(observation, year, self.codebook)
            item["images"] = {v: {**r, "url": f"/api/image?id={plot}&year={year}&view={v}"}
                              for (y, v), r in images.items() if y == year}
            timeline.append(item)
        result = dict(plot=identity, years=timeline, models=self.models(plot), states=STATES, colors=COLORS,
            methodology=evidence.get("methodology", METHOD), source_versions=evidence.get("source_versions", {}),
            cmap_source=str(source.relative_to(self.root)),
            outside_window_permits={"city": evidence.get("undated_permits", []),
                                    "assessor": evidence.get("undated_assessor_permits", [])},
            generated_at=datetime.now(timezone.utc).isoformat())
        with self.lock:
            self.histories[plot] = result
            while len(self.histories)>12:
                self.histories.popitem(last=False)
        return result

    def image(self, plot, year, view, outline=False):
        if view not in ("wide", "close", "wide_mask", "close_mask") or year not in YEARS:
            raise ValueError("Unknown image view or year")
        record = self.images(plot).get((year, view))
        if not record:
            raise ValueError("No saved image for this year and view")
        content = self.cache.read(record)
        if outline and view in ("wide", "close") and (year, view+"_mask") in self.images(plot):
            target = Image.open(io.BytesIO(content)).convert("RGB")
            mask = Image.open(io.BytesIO(self.cache.read(self.images(plot)[(year, view+"_mask")]))).convert("L")
            mask = mask.resize(target.size, Image.Resampling.NEAREST).point(lambda v: 255 if v>127 else 0)
            edge = ImageChops.subtract(mask.filter(ImageFilter.MaxFilter(5)), mask.filter(ImageFilter.MinFilter(5)))
            target.paste("#ffee65", mask=edge)
            stream = io.BytesIO(); target.save(stream, "JPEG", quality=93); content = stream.getvalue()
        return content

    def options(self, payload):
        if not isinstance(payload, dict):
            raise ValueError("Expected export options")
        plot = payload.get("plot_id", "")
        if not re.fullmatch(r"plot_[a-f0-9]{20}", plot):
            raise ValueError("Choose a parcel first")
        view = payload.get("view", "wide")
        if view not in ("wide", "close"):
            raise ValueError("Choose wide or close imagery")
        model_ids = payload.get("models", [])
        if not isinstance(model_ids, list) or not all(isinstance(m, str) for m in model_ids) or not set(model_ids)<= {m["id"] for m in self.specs}:
            raise ValueError("Unknown model selection")
        duration = payload.get("duration", 1200)
        if type(duration) is not int or not 300<=duration<=4000:
            raise ValueError("Frame duration must be 300–4000 milliseconds")
        note = payload.get("note", "")
        if not isinstance(note, str) or len(note)>220:
            raise ValueError("Presentation note must be at most 220 characters")
        return dict(plot_id=plot, view=view, models=list(dict.fromkeys(model_ids)),
                    duration=duration, note=note.strip(), outline=bool(payload.get("outline", True)))

    def start_export(self, payload):
        options = self.options(payload)
        with self.lock:
            if any(j["status"] in ("queued", "building") for j in self.jobs.values()):
                raise ValueError("An export is already building. Wait for it to finish.")
            job_id = secrets.token_hex(12)
            job = dict(id=job_id, status="queued", completed=0, total=16)
            self.jobs[job_id] = job
        self.executor.submit(self.export, job, options)
        return dict(job)

    def export(self, job, options):
        try:
            job.update(status="building", message="Loading the parcel history")
            history = self.history(options["plot_id"])
            if "site_state" in history.get("source_versions", {}):
                # Human decisions and evaluation assignments stay in the private viewer.
                history = dict(history, years=[{k:v for k,v in row.items() if k != "human_label"}
                                                for row in history["years"]])
            frames, missing = [], []
            for index, annual in enumerate(history["years"]):
                job["message"] = f"Rendering {annual['year']}"
                try:
                    image = self.image(options["plot_id"], annual["year"], options["view"], options["outline"])
                    issue = None
                except Exception as exc:
                    image, issue = None, str(exc)
                    missing.append(dict(year=annual["year"], reason=issue))
                frames.append(render_frame(history, index, options, image, issue))
                job["completed"] = index+1
            directory = self.export_directory/job["id"]
            directory.mkdir(parents=True, exist_ok=False)
            stem = re.sub(r"[^A-Za-z0-9]+", "-", history["plot"]["address"]).strip("-")[:70] or "parcel"
            stem += "-2010-2025-"+options["view"]
            gif = directory/(stem+".gif")
            frames[0].save(gif, save_all=True, append_images=frames[1:], duration=options["duration"],
                           loop=0, disposal=2, optimize=False)
            manifest = dict(history=history, presentation=options, missing_images=missing,
                            export_version="parcel-history-studio-v1")
            (directory/(stem+".json")).write_text(canonical(manifest), encoding="utf-8")
            (directory/(stem+".html")).write_text(offline_page(history, frames, options, missing), encoding="utf-8")
            frames[0].save(directory/(stem+".png"))
            files = {ext: f"/exports/{job['id']}/{stem}.{ext}" for ext in ("gif", "html", "json", "png")}
            job.update(status="complete", files=files, missing_images=missing,
                       directory=str(directory), message="Export ready")
        except Exception as exc:
            job.update(status="failed", message=str(exc))


@lru_cache(maxsize=30)
def font(size, bold=False):
    candidates = [Path("C:/Windows/Fonts")/("segoeuib.ttf" if bold else "segoeui.ttf"),
                  Path("/usr/share/fonts/truetype/dejavu")/("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")]
    for path in candidates:
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default(size=size)


def wrapped(draw, text, xy, width, size=22, fill="#243c3d", bold=False, lines=3):
    words = str(text).split()
    output, current = [], ""
    f = font(size, bold)
    for word in words:
        proposed = (current+" "+word).strip()
        if current and draw.textlength(proposed, font=f)>width:
            output.append(current); current = word
        else:
            current = proposed
    if current: output.append(current)
    if len(output)>lines:
        output = output[:lines]
        while draw.textlength(output[-1]+"…", font=f)>width:
            output[-1] = output[-1][:-1]
        output[-1] += "…"
    for i, line in enumerate(output):
        draw.text((xy[0], xy[1]+i*(size+6)), line, font=f, fill=fill)
    return len(output)*(size+6)


def cmap_text(cmap):
    if cmap.get("status") != "observed":
        return {"no_inventory_year":"No inventory this year",
                "no_spatial_match":"No spatial match in saved data",
                "incomplete_spatial_match":"Incomplete spatial match"}.get(cmap.get("status"), "Inventory unavailable")
    share = cmap.get("vacant_share")
    if share is None:
        return "Vacant share unavailable"
    return f"{share:.0%} mapped vacant · {cmap.get('major_code') or '?'} {cmap.get('major_description') or ''}".strip()


def model_cell(model, index):
    """Keep binary probabilities, native CMAP codes and physical states distinct."""
    code = model["history"][index]
    if code == "?":
        return "?", "Unscored", COLORS["?"]
    kind = model.get("kind", "state")
    if kind == "binary":
        probability = model["values"][index]
        label = "Vacant" if probability >= .5 else "Not vacant"
        return f"{probability*100:.1f}", f"{label} · {probability:.1%}", COLORS["V"] if probability >= .5 else "#6d7b88"
    if kind == "cmap":
        color = COLORS["V"] if code.startswith("41") else COLORS["C"] if code.startswith("42") else "#527e71" if code.startswith("11") else "#6d7b88"
        return code, code+" · "+model.get("labels", {}).get(code, "CMAP land use"), color
    return code, STATES.get(code, "Unscored"), COLORS.get(code, COLORS["?"])


def draw_model_history(draw, history, index, options, y0=810):
    models = [m for m in history["models"] if m["id"] in options["models"]]
    current = "site_state" in history.get("source_versions", {})
    draw.text((38, y0), "V13 SITE STATES" if current else "HISTORICAL MODELS", font=font(16, True), fill="#56716a")
    start_x, cell = 350, 47
    for i, year in enumerate(YEARS):
        draw.text((start_x+i*cell+10, y0), str(year)[2:], font=font(17, i==index), fill="#243c3d")
    draw.text((1122, y0), "SELECTED YEAR", font=font(15, True), fill="#56716a")
    for j, model in enumerate(models):
        y = y0+32+j*48
        if model.get("current"):
            draw.rounded_rectangle((25, y-5, 1415, y+41), radius=8, fill="#e1edda", outline="#315c45", width=3)
        wrapped(draw, model["label"], (38, y), 300, 18, bold=bool(model.get("current")), lines=1)
        wrapped(draw, model.get("subtitle", "Saved site-state predictions"), (38, y+23), 300, 13, fill="#56716a", lines=1)
        for i in range(16):
            label, _, color = model_cell(model, i)
            xx = start_x+i*cell
            draw.rounded_rectangle((xx, y, xx+42, y+34), radius=5, fill=color, outline="#142b2a" if i==index else None, width=3)
            size = 13 if len(label)>2 else 18
            f = font(size, True)
            draw.text((xx+(42-draw.textlength(label,font=f))/2, y+(34-size)/2-2), label, font=f, fill="#555f5b" if label=="?" else "white")
        wrapped(draw, model_cell(model, index)[1], (1122, y), 275, 16, lines=2)
    end = y0+38+len(models)*48
    scope = ("V13 uses five CMAP inventories. The vacancy row shows residential vacancy only (4110). Human decisions stay in the private viewer."
             if current else "Historical methods only. Binary rows show vacancy probability. The CMAP model predicts land use.")
    wrapped(draw, scope, (38, end), 1360, 16, lines=2)
    wrapped(draw, "Site states: R Housing · N Nonresidential · B Building/use unknown · C Construction/demolition · A Accessory · Y Side yard · O Active open land · V Unused vacant · ? Unscored", (38, end+43), 1360, 15, lines=2)
    return end+87


def render_frame(history, index, options, image_bytes=None, image_issue=None):
    models = [m for m in history["models"] if m["id"] in options["models"]]
    height = 1085 + len(models)*48
    canvas = Image.new("RGB", (1440, height), "#f6f4ec")
    draw = ImageDraw.Draw(canvas)
    annual, plot = history["years"][index], history["plot"]
    draw.rectangle((0, 0, 1440, 9), fill="#254c47")
    draw.text((38, 23), "PARCEL / HISTORY     ·     CHICAGO     ·     2010—2025", font=font(17, True), fill="#56716a")
    wrapped(draw, plot["address"], (38, 53), 1130, 36, bold=True, lines=1)
    wrapped(draw, plot["community_area"]+"   ·   PIN "+", ".join(plot["member_pins"]), (38, 103), 1320, 22, lines=2)
    draw.text((1245, 52), str(annual["year"]), font=font(53, True), fill="#254c47")
    left = (38, 170, 706, 738)
    draw.rounded_rectangle(left, radius=12, fill="#e2e4dc")
    if image_bytes:
        image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        image = ImageOps.contain(image, (668, 568), Image.Resampling.LANCZOS)
        canvas.paste(image, (38+(668-image.width)//2, 170+(568-image.height)//2))
    else:
        wrapped(draw, "Aerial unavailable", (160, 390), 440, 30, bold=True)
        wrapped(draw, "This frame is kept in the history. No other year is substituted.", (130, 440), 490, 22)
    view = "Wide aerial" if options["view"]=="wide" else "Close crop"
    date = annual.get("acquisition_date") or "exact acquisition date unavailable"
    wrapped(draw, f"{view} · {date}", (38, 750), 668, 18, lines=2)
    x, width = 740, 660
    draw.text((x, 166), "WHAT THE RECORDS SAY", font=font(17, True), fill="#56716a")
    classes = list(dict.fromkeys(c["code"]+" · "+c["description"] for c in annual["classes"]))
    for y, label, text, foot in [
        (202, "ASSESSOR CLASS", "; ".join(classes) or "No same-year class recorded", "Tax classification ≠ physical condition. All classes stay distinct."),
        (362, "CMAP RESIDENTIAL VACANCY" if "site_state" in history.get("source_versions", {}) else "CMAP VACANCY", cmap_text(annual["cmap"]),
         "Missing join ≠ non-vacant. See source details for coverage." if annual["cmap"].get("status") in ("no_spatial_match", "incomplete_spatial_match")
         else "Observed inventory only. Gaps are never carried forward."),
    ]:
        draw.rounded_rectangle((x, y, 1402, y+145), radius=10, fill="white")
        draw.text((x+20, y+13), label, font=font(16, True), fill="#56716a")
        wrapped(draw, text, (x+20, y+42), width-40, 23, bold=True, lines=2)
        wrapped(draw, foot, (x+20, y+113), width-40, 16, lines=1)
    permits = annual["permits"]
    city = sum(p["source"]=="city" for p in permits)
    assessor = len(permits)-city
    draw.rounded_rectangle((x, 522, 1402, 738), radius=10, fill="white")
    draw.text((x+20, 535), "PERMITS ISSUED THIS YEAR", font=font(16, True), fill="#56716a")
    draw.text((x+20, 565), f"{city} city  /  {assessor} assessor", font=font(28, True), fill="#243c3d")
    detail = " | ".join(f"{p['source'].title()} {p['number']}: {p['description']}" for p in permits)
    wrapped(draw, detail or "No matched permits in the saved records.", (x+20, 610), width-40, 19, lines=3)
    draw.text((x+20, 706), "Issue date ≠ completion. Feeds may describe the same permit.", font=font(16), fill="#56716a")
    y = draw_model_history(draw, history, index, options)
    if options.get("note"):
        wrapped(draw, "PRESENTER NOTE   "+options["note"], (38, y), 1360, 19, lines=2)
    wrapped(draw, "Source details and full permits accompany the HTML and JSON export.", (38, height-33), 1360, 15, lines=1)
    return canvas


def offline_page(history, frames, options, missing):
    embedded = []
    for frame in frames:
        out = io.BytesIO(); frame.save(out, "JPEG", quality=91)
        embedded.append("data:image/jpeg;base64,"+base64.b64encode(out.getvalue()).decode())
    data = json.dumps(dict(frames=embedded, history=history, options=options, missing=missing), ensure_ascii=True).replace("<", "\\u003c")
    title = html.escape(history["plot"]["address"]+" · "+history["plot"]["community_area"]+" · PIN "+", ".join(history["plot"]["member_pins"]))
    return f'''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>body{{margin:0;background:#f6f4ec;color:#243c3d;font:16px system-ui}}main{{max-width:1440px;margin:auto;padding:16px}}nav{{display:flex;gap:16px;align-items:center;position:sticky;top:0;background:#f6f4ec;padding:12px}}button,select{{padding:9px;border:1px solid #b4c1b8;border-radius:6px;background:white}}input{{flex:1}}img{{width:100%;display:block}}pre{{white-space:pre-wrap;word-break:break-word;font:14px/1.6 monospace}}summary{{cursor:pointer;padding:12px}}p{{line-height:1.6}}</style>
<main><nav><button id="play">Play</button><strong id="year">2010</strong><input aria-label="Year" id="seek" type="range" min="0" max="15" value="0"><select id="speed" aria-label="Playback speed"><option value="1200">1.2 seconds / year</option><option value="2000">2 seconds / year</option><option value="500">0.5 seconds / year</option></select></nav>
<img id="frame" alt="Parcel imagery, administrative evidence and model history"><p id="warning"></p><details><summary>Evidence for the selected year · full permit descriptions</summary><pre id="records"></pre></details><details><summary>Model provenance and interpretation</summary><pre id="models"></pre></details><details><summary>Method and source snapshots</summary><pre id="method"></pre></details></main>
<script type="application/json" id="data">{data}</script><script>
const d=JSON.parse(document.getElementById('data').textContent),el=id=>document.getElementById(id);let i=0,t=null;
if(![...el('speed').options].some(o=>Number(o.value)===d.options.duration))el('speed').add(new Option((d.options.duration/1000)+' seconds / year',d.options.duration));el('speed').value=d.options.duration;
function show(){{el('frame').src=d.frames[i];el('year').textContent=2010+i;el('seek').value=i;el('records').textContent=JSON.stringify(d.history.years[i],null,2);}}
function stop(){{clearInterval(t);t=null;el('play').textContent='Play';}}
el('play').onclick=()=>{{if(t)stop();else{{t=setInterval(()=>{{i=(i+1)%16;show();}},Number(el('speed').value));el('play').textContent='Pause';}}}};
el('seek').oninput=e=>{{stop();i=Number(e.target.value);show();}};el('speed').onchange=stop;
el('models').textContent=JSON.stringify(d.history.models.filter(m=>d.options.models.includes(m.id)),null,2);
el('method').textContent=JSON.stringify({{methodology:d.history.methodology,sources:d.history.source_versions,cmap_source:d.history.cmap_source,outside_window_permits:d.history.outside_window_permits,presentation:d.options}},null,2);
el('warning').textContent=d.missing.length?'Missing aerial frames: '+d.missing.map(x=>x.year).join(', ')+'. The missing frames are retained.':'Self-contained presentation · all 16 aerials included · no connection required.';show();
</script></html>'''


def make_studio_server(studio, port=8772):
    assets = Path(__file__).parent/"history_studio_web"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_): pass

        def local(self):
            hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
            return self.headers.get("Host") in hosts and (not self.headers.get("Origin") or self.headers["Origin"] in {"http://"+h for h in hosts})

        def send(self, status, value, mime="application/json; charset=utf-8", filename=None):
            data = value if isinstance(value, bytes) else canonical(value).encode()
            self.send_response(status)
            for key, value in {"Content-Type":mime, "Content-Length":str(len(data)), "Cache-Control":"no-store",
                    "X-Content-Type-Options":"nosniff", "Referrer-Policy":"no-referrer",
                    "Content-Security-Policy":"default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'"}.items():
                self.send_header(key, value)
            if filename: self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            try: self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError): pass

        def do_GET(self):
            if not self.local(): return self.send(403, {"error":"Local access only"})
            url = urlsplit(self.path); q = parse_qs(url.query)
            arg = lambda name, default="": q.get(name, [default])[0]
            try:
                if url.path in ("/", "/app.js", "/style.css"):
                    name, mime = {"/":("index.html", "text/html"), "/app.js":("app.js", "text/javascript"), "/style.css":("style.css", "text/css")}[url.path]
                    return self.send(200, (assets/name).read_bytes(), mime+"; charset=utf-8")
                if hasattr(studio, "check_release"):
                    studio.check_release()
                if url.path == "/health": return self.send(200, dict(app="parcel-history-studio-v1", root=str(studio.root), release=getattr(studio, "identity", "historical")))
                if url.path == "/api/state": return self.send(200, dict(years=YEARS, models=studio.specs, states=STATES, colors=COLORS, token=studio.token, release=getattr(studio, "identity", "historical")))
                if url.path == "/api/search": return self.send(200, studio.search(arg("q"), int(arg("offset", "0"))))
                if url.path == "/api/history": return self.send(200, studio.history(arg("id")))
                if url.path == "/api/image":
                    content = studio.image(arg("id"), int(arg("year")), arg("view"), arg("outline")=="1")
                    return self.send(200, content, "image/png" if arg("view").endswith("mask") else "image/jpeg")
                if url.path == "/api/job":
                    if arg("id") not in studio.jobs: return self.send(404, {"error":"Export not found"})
                    return self.send(200, dict(studio.jobs[arg("id")]))
                if url.path.startswith("/exports/"):
                    target = (studio.export_directory/url.path.removeprefix("/exports/")).resolve()
                    if not target.is_relative_to(studio.export_directory.resolve()) or not target.is_file():
                        return self.send(404, {"error":"File not found"})
                    mime = {".gif":"image/gif", ".png":"image/png", ".json":"application/json", ".html":"text/html"}.get(target.suffix)
                    if not mime: return self.send(404, {"error":"File not found"})
                    return self.send(200, target.read_bytes(), mime, target.name)
                return self.send(404, {"error":"Not found"})
            except (ValueError, KeyError, TypeError) as exc: return self.send(400, {"error":str(exc)})
            except Exception as exc: return self.send(500, {"error":"Could not load saved evidence: "+str(exc)})

        def do_POST(self):
            if not self.local() or self.headers.get("X-History-Token") != studio.token:
                return self.send(403, {"error":"Reload this local page before exporting"})
            if urlsplit(self.path).path != "/api/export": return self.send(404, {"error":"Not found"})
            try:
                if hasattr(studio, "check_release"):
                    studio.check_release()
                size = int(self.headers.get("Content-Length", "0"))
                if not 0<size<=8192: raise ValueError("Invalid export request size")
                return self.send(202, studio.start_export(json.loads(self.rfile.read(size))))
            except (ValueError, TypeError) as exc: return self.send(400, {"error":str(exc)})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
