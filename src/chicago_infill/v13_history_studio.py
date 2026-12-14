"""Serve just the selected V13 data and any matching predictions."""
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
import re

import duckdb
import pyarrow.parquet as pq

from .assessor_class_descriptions import describe_class
from .parcel_history_studio import HistoryStudio, YEARS, read_json
from .plot_year_review import assemble_timeline, digest, rows, source_year
from .portable_catalog import bind_v13


def release_identity(release):
    scores = release / "scores.json"
    return "v13/" + digest(release / "manifest.json") + "/" + (digest(scores) if scores.is_file() else "unscored")


@lru_cache(maxsize=1)
def community_boundaries(directory):
    from pyproj import Transformer
    import shapely
    from shapely.geometry import shape
    from shapely.ops import transform

    manifest = read_json(directory / "manifest.json")
    layer = next(entry for entry in manifest["layers"] if entry["kind"] == "community")
    path = directory / layer["data_file"]
    if digest(path) != layer["data_sha256"]:
        raise ValueError("Community boundaries have changed")
    records = read_json(path)
    project = Transformer.from_crs(4326, 3435, always_xy=True).transform
    shapes = [shapely.make_valid(transform(project, shape(row["the_geom"]))) for row in records]
    return shapes, records, layer["code_field"], layer["label_field"]


class V13Studio(HistoryStudio):
    """The source registry and model discovery of historical Studio do not run here."""

    def __init__(self, root, release, scores=None, *, cloud_factory=None, export_directory=None):
        self.release = Path(release).resolve()
        self.identity = release_identity(self.release)
        self.inputs = self.release / "inputs"
        self.catalog_path = self.inputs / "catalog.duckdb"
        self.search_path = self.inputs / "search.parquet"
        self._setup(root, cloud_factory, export_directory, self.release / "images/cache", self.inputs / "cmap/codebook.json")
        self.specs = []
        if scores is not None:
            self.specs.append(dict(id="v13", label="Site-state model · V13", current=True,
                subtitle="Predicted annual site state", kind="state", scope="Any eligible CMAP inventory",
                note="Predictions for this release are separate from human reviews.",
                path=Path(scores).resolve().relative_to(self.root).as_posix(), column="predicted_state",
                prediction_file_sha256=digest(scores)))

    @contextmanager
    def connect(self):
        with super().connect() as db:
            bind_v13(db, self.release)
            yield db

    def check_release(self):
        if self.identity != release_identity(self.release):
            raise ValueError("The V13 release changed. Restart Parcel History Studio to load it.")

    def search(self, query="", offset=0):
        query = query.strip()[:120]
        pin = re.sub(r"[-\s]", "", query)
        if pin.isdigit() and len(pin) == 14:
            pin = pin[:10]
        with duckdb.connect(config={"threads": 2, "memory_limit": "256MB"}) as db:
            matches = rows(db, """
                SELECT * FROM read_parquet(?)
                WHERE ?='' OR contains(lower(address), lower(?)) OR contains(plot_id, ?)
                           OR contains(member_pins, ?)
                ORDER BY CASE WHEN member_pins=? OR plot_id=? THEN 0 ELSE 1 END, address, plot_id
                LIMIT 26 OFFSET ?
            """, [str(self.search_path), query, query, query, pin, pin, query, max(0, offset)])
        return dict(items=matches[:25], has_more=len(matches) > 25, offset=offset)

    @lru_cache(maxsize=64)
    def member(self, plot):
        if not re.fullmatch(r"plot_[a-f0-9]{20}", plot):
            raise ValueError("Choose a parcel from the V13 search results")
        matches = pq.read_table(self.search_path, filters=[("plot_id", "==", plot)]).to_pylist()
        if len(matches) != 1:
            raise ValueError("This plot is outside the V13 roster")
        record = matches[0]
        record["member_pins"] = record["member_pins"].split(" | ")
        return record

    def image_records(self, plot):
        # Also restrict direct /api/image requests. The source archive covers more plots.
        self.member(plot)
        paths = {y: self.release / f"images/committed_{y}.parquet" for y in YEARS}
        with duckdb.connect(config={"threads": 2, "memory_limit": "384MB"}) as db:
            items = rows(db, "SELECT * FROM read_parquet(?) WHERE plot_id=? ORDER BY year",
                         [[str(path) for path in paths.values()], plot])
        if [r["year"] for r in items] != YEARS:
            raise ValueError("Missing or duplicate V13 image records")
        for item in items:
            yield paths[item["year"]], item

    def observations(self, plot):
        source = self.inputs / "cmap.parquet"
        data = pq.read_table(source, filters=[("plot_id", "==", plot)]).to_pylist()
        if len({row["year"] for row in data}) != len(data):
            raise ValueError("Duplicate CMAP observations")
        return source, {int(r["year"]): r for r in data}

    def geography(self, plot):
        import shapely
        from .plot_review_geography import boundary_overlaps

        with duckdb.connect(config={"threads": 1, "memory_limit": "256MB"}) as db:
            row = db.execute("SELECT geometry_wkb FROM read_parquet(?) WHERE plot_id=?",
                             [str(self.inputs / "reference_footprints.parquet"), plot]).fetchone()
        if not row or not row[0]:
            return {"layers": []}
        geom = shapely.make_valid(shapely.from_wkb(row[0]))
        matches = boundary_overlaps(geom, *community_boundaries(self.inputs / "geography"))
        return {"layers": [dict(kind="community", matches=matches)]}

    def evidence(self, plot):
        identity = dict(self.member(plot), geography=self.geography(plot))
        pins = identity["member_pins"]
        marks = ",".join("?" for _ in pins)
        with self.connect() as db:
            universe, chars = [
                rows(db, f'''SELECT DISTINCT pin, year, "class" FROM {table}
                             WHERE _pin10 IN ({marks}) ORDER BY year,pin,"class"''', pins)
                for table in ("universe", "characteristics")
            ]
            city = rows(db, f"""
                SELECT id,permit_,issue_date,permit_type,permit_status,work_description,pin_list,_raw_file,_source_row
                FROM city_permits WHERE id IN (SELECT id FROM permit_links WHERE pin10 IN ({marks}))
                ORDER BY issue_date,id
            """, pins)
            assessor = rows(db, f"""
                SELECT pin, date_issued, coalesce(nullif(permit_number,''),local_permit_number) AS permit_number,
                       status,job_code_primary,work_description,_raw_file,_source_row
                FROM assessor_permits WHERE _pin10 IN ({marks}) ORDER BY date_issued,permit_number
            """, pins)
            annual = rows(db, """
                SELECT year,geometry_year,imagery_acquisition_date,imagery_date_precision
                FROM read_parquet(?) WHERE plot_id=? ORDER BY year
            """, [[str(self.inputs / f"annual/plots_{y}.parquet") for y in YEARS], plot])
        if [r["year"] for r in annual] != YEARS:
            raise ValueError("Missing or duplicate V13 annual records")
        timeline = assemble_timeline(YEARS, annual, chars, universe, [], [], city, assessor)
        by_year = {r["year"]: r for r in timeline}
        with duckdb.connect(str(self.inputs / "physical_assessor.duckdb"), read_only=True) as db:
            bind_v13(db, self.release, physical=True)
            for info in rows(db, "SELECT * FROM site_year WHERE plot_id=?", [plot]):
                by_year[info["year"]]["physical_site_assessor"] = info
            # Show successor accounts only for accepted physical matches, with their own identifying PIN.
            matched = rows(db, """
                SELECT p.year,p.pin10,p.class_codes FROM site_pin_year p JOIN site_year s USING(plot_id,year)
                WHERE p.plot_id=? AND s.match_status='matched' ORDER BY p.year,p.pin10
            """, [plot])
            for match in matched:
                info = by_year[match["year"]]["physical_site_assessor"]
                for code in (match["class_codes"] or "").split("|"):
                    if code:
                        info.setdefault("classes", []).append(dict(pin=match["pin10"], code=code,
                            source="physical match", description=describe_class(code)["description"]))
        reviews = pq.read_table(self.release / "labels/labels.parquet",
                                columns=["year", "site_state", "supervised", "tabular_split"],
                                filters=[("plot_id", "==", plot)]).to_pylist()
        for review in reviews:
            row = by_year[review["year"]]
            if "human_label" in row:
                raise ValueError("Duplicate human review in the active release")
            row["human_label"] = review
        return dict(plot=identity, years=timeline, source_versions={"site_state": self.identity},
                    undated_permits=[p for p in city if source_year(p["issue_date"]) not in YEARS],
                    undated_assessor_permits=[p for p in assessor if source_year(p["date_issued"]) not in YEARS],
                    methodology=[
                        "V13 includes plots that qualified in at least one of the five available CMAP inventories.",
                        "The CMAP vacancy row measures code 4110 only. Each inventory uses its dated footprint.",
                        "The assessor rows distinguish original PINs from matched successor accounts.",
                        "Permit counts use original member PINs and issue years. Issuance does not establish completion.",
                        "Human decisions remain separate from model predictions. A blank year has no human decision.",
                        "Service years do not establish exact image acquisition dates.",
                    ])
