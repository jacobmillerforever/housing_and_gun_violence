"""Local annual plot review, independent of image acquisition and model runs."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import csv
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import re
from pathlib import Path
import secrets
import sqlite3
import threading
from urllib.parse import parse_qs, urlsplit

import duckdb
import pyarrow.parquet as pq
import shapely

from .inspection import manifests, parquet_files, sqlstr
from .portable_catalog import bind_views, review_paths
from .assessor_class_descriptions import add_class_descriptions

VERSION = "plot-year-review-v2"
SOURCES = ("characteristics", "universe", "values", "addresses", "city_permits",
           "assessor_permits", "city_land", "exempt")
EXPORT_FIELDS = ("plot_id", "year", "vacant", "member_pins", "reviewer", "notes",
                 "reviewed_at_utc", "revision", "evidence_sha256", "dataset_version",
                 "image_id", "p_vacant", "image_status", "score_status",
                 "assessor_classes", "building_cards", "city_permits", "assessor_permits",
                 "cmap_status", "cmap_inventory_year", "cmap_vacant_presence", "cmap_vacant_share",
                 "cmap_residential_vacant_share", "cmap_vacant_codes")
EXPORT_FIELDS += ("image_sha256", "model_sha256", "annotation_target", "imagery_acquisition_date",
                  "imagery_date_precision", "primary_stratum", "spatial_split")
EXPORT_FIELDS += ("annotation_purpose", "predicted_vacant", "prediction_p_vacant",
                  "prediction_model_sha256", "prediction_review_result")
CMAP_VACANT_CODES = ("4110", "4120", "4130", "4140")


def now():
    return datetime.now(timezone.utc).isoformat()


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, default=str)


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def rows(con, sql, parameters=()):
    result = con.execute(sql, parameters)
    names = [c[0] for c in result.description]
    return [dict(zip(names, row)) for row in result.fetchall()]


def prepare_cmap(root, destination):
    """Cache all vacant inventory categories, independently of model weak labels."""
    destination = Path(destination)
    prepared = []
    for year in (2010, 2015, 2020, 2023):
        source = Path(root) / f"data/interim/research/advisor_deck/cmap_{year}.parquet"
        target = destination / f"cmap_vacant_{year}.parquet"
        if not source.exists():
            continue
        if not target.exists():
            table = pq.read_table(source, columns=["OBJECTID", "LANDUSE", "geometry_wkb"],
                                  filters=[("LANDUSE", "in", list(CMAP_VACANT_CODES))])
            temporary = target.with_suffix(".building.parquet")
            pq.write_table(table, temporary, compression="zstd")
            temporary.replace(target)
            target.with_suffix(".json").write_text(canonical(dict(inventory_year=year,
                source=str(source.resolve()), source_sha256=digest(source), cached_sha256=digest(target),
                rows=table.num_rows, vacant_codes=CMAP_VACANT_CODES, crs="EPSG:3435")), encoding="utf-8")
        prepared.append(year)
    return prepared


class CmapLayer:
    def __init__(self, path):
        table = pq.read_table(path)
        self.codes = table["LANDUSE"].to_pylist()
        self.ids = table["OBJECTID"].to_pylist()
        self.geometries = shapely.make_valid(shapely.from_wkb(table["geometry_wkb"].to_numpy()))
        self.tree = shapely.STRtree(self.geometries)

    def overlap(self, geometry):
        cuts, by_code, features = [], {}, []
        for i in self.tree.query(geometry, predicate="intersects"):
            cut = geometry.intersection(self.geometries[i])
            if cut.area <= 0:
                continue
            code = str(self.codes[i])
            cuts.append(cut)
            by_code.setdefault(code, []).append(cut)
            features.append(dict(object_id=self.ids[i], code=code))
        share = shapely.union_all(cuts).area / geometry.area if cuts else 0.0
        residential = shapely.union_all(by_code.get("4110", [])).area / geometry.area
        return dict(vacant_presence=bool(cuts), vacant_share=min(1.0, share),
                    residential_vacant_share=min(1.0, residential), codes=sorted(by_code),
                    features=features)


def prepare_review(root, destination, start=2010, end=2025):
    """Freeze an index and read-only source views; never inspect images or scores."""
    root, destination = Path(root).resolve(), Path(destination).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / "catalog.duckdb"
    if target.exists():
        catalog = ReviewCatalog(target)
        if catalog.metadata["years"] != list(range(start, end + 1)):
            raise ValueError("Existing review has different years; use a new preparation directory")
        return catalog.metadata
    inventory = root / "output/residential-plots-v1/plot_inventory.parquet"
    membership = root / "output/residential-plots-v1/membership/parcel_to_plot.parquet"
    annual = [root / f"output/residential-plots-v1/manifests/plots_{y}.parquet"
              for y in range(start, end + 1)]
    chosen = manifests(root)
    source_files, versions = {}, {}
    for name in SOURCES:
        if name not in chosen or chosen[name].get("status") != "complete_for_scope":
            raise ValueError(f"Missing complete local source: {name}")
        included = [chosen[name], *[m for n, m in chosen.items() if n.startswith(name + "_geo_supplement_")]]
        source_files[name] = [str(Path(p).resolve()) for m in included for p in parquet_files(root, m)]
        versions[name] = [{"run": m["run"], "source": m["source"], "started_at": m["started_at"]}
                          for m in included]
    for path in [inventory, membership, *annual, *[Path(p) for ps in source_files.values() for p in ps]]:
        if not path.is_file():
            raise ValueError(f"Missing input: {path}")
    temporary = destination / "catalog.building.duckdb"
    if temporary.exists():
        raise ValueError(f"An unfinished preparation exists at {temporary}; inspect it before retrying")
    con = duckdb.connect(str(temporary), config={"threads": 2, "memory_limit": "768MB"})
    try:
        con.execute("SET preserve_insertion_order=false")
        con.execute("SET temp_directory=" + sqlstr((destination / "scratch").as_posix()))
        for name, files in source_files.items():
            con.execute(f'CREATE VIEW "{name}" AS SELECT * FROM read_parquet({files!r}, union_by_name=true, hive_partitioning=false)')
        con.execute(f"CREATE TABLE members AS SELECT * FROM read_parquet({sqlstr(membership.as_posix())})")
        con.execute("CREATE UNIQUE INDEX member_pin ON members(pin10)")
        con.execute("CREATE INDEX member_plot ON members(plot_id)")
        con.execute(f"""CREATE TABLE plots AS SELECT plot_id, member_pins, member_count,
            grouping_status, first_residential_year, last_residential_year, eligible_image_count
            FROM read_parquet({sqlstr(inventory.as_posix())})""")
        con.execute("CREATE UNIQUE INDEX plot_id ON plots(plot_id)")
        print("Preparing plot addresses from the saved assessor records...", flush=True)
        con.execute("""CREATE TEMP TABLE latest_addresses AS
            SELECT a._pin10 AS pin10, a.prop_address_full AS address
            FROM addresses a JOIN members m ON m.pin10=a._pin10
            WHERE coalesce(a.prop_address_full,'')<>''
            QUALIFY row_number() OVER (PARTITION BY a._pin10
                ORDER BY try_cast(a.year AS INTEGER) DESC, a.prop_address_full, a.pin)=1""")
        con.execute("""CREATE TABLE search_index AS SELECT p.plot_id, p.member_count,
            p.grouping_status, array_to_string(p.member_pins,' | ') AS member_pins,
            coalesce(string_agg(DISTINCT a.address, ' / ' ORDER BY a.address),'') AS address
            FROM plots p JOIN members m USING(plot_id) LEFT JOIN latest_addresses a USING(pin10)
            GROUP BY p.plot_id,p.member_count,p.grouping_status,p.member_pins""")
        con.execute("CREATE UNIQUE INDEX search_plot ON search_index(plot_id)")
        con.execute(f"CREATE VIEW annual AS SELECT * FROM read_parquet({[p.as_posix() for p in annual]!r},union_by_name=true,hive_partitioning=false)")
        # Explode directly from the same frozen permit source, preserving PIN type.
        con.execute("""CREATE TABLE permit_links AS WITH tokens AS (
            SELECT id, regexp_replace(trim(unnest(regexp_split_to_array(pin_list,'[|,;]'))),
                '[-[:space:]]','','g') AS pin FROM city_permits
            ) SELECT DISTINCT id, left(pin,10) AS pin10, pin AS original_pin,
            CASE WHEN length(pin)=14 THEN 'PIN14' ELSE 'PIN10' END AS identifier_type
            FROM tokens WHERE regexp_full_match(pin,'[0-9]{10}([0-9]{4})?')""")
        con.execute("CREATE INDEX permit_pin ON permit_links(pin10)")
        cclba = root / "data/interim/research/vacancy_audit/cclba_transactions.parquet"
        if cclba.exists():
            con.execute(f"CREATE VIEW cclba AS SELECT * FROM read_parquet({sqlstr(cclba.as_posix())})")
        metadata = dict(version=VERSION, created_at=now(), years=list(range(start, end + 1)),
                        plot_count=con.execute("SELECT count(*) FROM plots").fetchone()[0],
                        dataset_version="residential-plots-v1", source_versions=versions,
                        inventory_sha256=digest(inventory), membership_sha256=digest(membership),
                        image_status="pending", score_status="pending", cclba_available=cclba.exists(),
                        catalog=str(target), source_root=str(root))
        con.execute("CREATE TABLE metadata(payload VARCHAR)")
        con.execute("INSERT INTO metadata VALUES (?)", [canonical(metadata)])
        con.execute("CHECKPOINT")
    finally:
        con.close()
    temporary.rename(target)
    (destination / "preparation.json").write_text(canonical(metadata) + "\n", encoding="utf-8")
    return metadata


class ReviewCatalog:
    def __init__(self, path, use_bundle=True, bundle_directory=None):
        self.path = Path(path).resolve()
        if not self.path.is_file():
            raise ValueError("Prepare the plot review catalog first")
        self._relocated = {}
        with self.connect() as con:
            self.metadata = json.loads(con.execute("SELECT payload FROM metadata").fetchone()[0])
            self._relocated = review_paths(con, self.path, self.metadata)
        self.metadata["cmap_years"] = [year for year in (2010,2015,2020,2023)
                                       if (self.path.parent / f"cmap_vacant_{year}.parquet").exists()]
        self._cmap_layers = {}
        self.bundle = None
        self.zoning = None
        self.tax_sales = None
        self.tabular = None
        self.population = None
        self.commercial = None
        self.reference_geography = None
        from .plot_population import population_directory
        population_path = population_directory(self.metadata['source_root'])
        if (Path(self.metadata['source_root']) / 'config/plot_population_v2.json').is_file() and not (population_path / 'manifest.json').is_file():
            raise ValueError('Prepare the required population screen before opening the review app')
        if (population_path / 'manifest.json').is_file():
            from .plot_population import PlotPopulation
            self.population = PlotPopulation(population_path, digest(self.path))
            self.metadata['population'] = self.population.metadata
        bundle_path = Path(self.metadata["source_root"]) / "data/interim/research/plot_review_600_v1"
        replacement_path = bundle_path.with_name('plot_review_600_v2')
        if (replacement_path / 'READY.json').is_file():
            bundle_path = replacement_path
        road_path = bundle_path.with_name('plot_review_600_v3')
        if (road_path / 'READY.json').is_file():
            bundle_path = road_path
        if bundle_directory is not None:
            bundle_path = Path(bundle_directory).resolve()
        if use_bundle and (bundle_path / "bundle.json").is_file():
            from .plot_review_bundle import ReviewBundle
            self.bundle = ReviewBundle(bundle_path)
            if self.population:
                self.bundle.excluded_ids = self.population.excluded_ids
            if self.bundle.metadata["source_catalog_sha256"] != digest(self.path):
                raise ValueError("Review bundle was prepared from a different source catalog")
            self.metadata.update(review_sample=self.bundle.metadata, require_image_labels=True,
                                 image_status="available", score_status="available")
            active = [r for r in self.bundle.selection if r['plot_id'] not in self.bundle.excluded_ids]
            self.metadata['active_review_sample'] = dict(plots=len(active),
                excluded_plots=len(self.bundle.selection)-len(active),
                replaced_rr_plots=self.bundle.metadata.get('replaced_rr_plots',0),
                replaced_road_plots=self.bundle.metadata.get('replaced_road_plots',0),
                available_images=sum(len(r['available_years']) for r in active))
            zoning_path = bundle_path / 'zoning_v1'
            if (zoning_path / 'manifest.json').is_file():
                from .plot_review_zoning import ZoningSupplement
                self.zoning = ZoningSupplement(zoning_path, bundle_path)
            tax_sales_path = bundle_path / 'tax_sales_v1'
            if (tax_sales_path / 'manifest.json').is_file():
                from .plot_review_tax_sales import TaxSaleSupplement
                self.tax_sales = TaxSaleSupplement(tax_sales_path, bundle_path)
        if (Path(self.metadata['source_root'])/'output/vacancy-tabular-v1/READY.json').is_file():
            from .plot_review_tabular import TabularSupplement
            self.tabular = TabularSupplement(self.metadata['source_root'], self.bundle)
            self.metadata['tabular_model'] = self.tabular.metadata
        commercial_path = Path(self.metadata['source_root'])/'data/interim/research/assessor_commercial_v1'
        if (commercial_path/'manifest.json').is_file():
            from .assessor_commercial import CommercialSupplement
            self.commercial = CommercialSupplement(commercial_path, digest(self.path))
            self.metadata['commercial_assessor'] = dict(version=self.commercial.metadata['version'],
                source_years=self.commercial.metadata['source_years'],counts=self.commercial.metadata['counts'])
        geography_path = Path(self.metadata['source_root'])/'data/raw/plot_review_geography_v1/manifest.json'
        if geography_path.is_file():
            from .plot_review_geography import PlotReferenceGeography
            self.reference_geography = PlotReferenceGeography(self.metadata['source_root'])

    def cmap(self, year, geometry_wkb):
        base = dict(inventory_year=year, vacant_presence=None, vacant_share=None,
                    residential_vacant_share=None, codes=[], features=[])
        if year not in self.metadata["cmap_years"]:
            return dict(base, status="inventory_unavailable" if year in (2010,2013,2015,2018,2020,2023)
                        else "no_inventory_year")
        if geometry_wkb is None:
            return dict(base, status="plot_geometry_unavailable")
        geometry = shapely.make_valid(shapely.from_wkb(geometry_wkb))
        if geometry.is_empty or geometry.area <= 0:
            return dict(base, status="plot_geometry_unavailable")
        if year not in self._cmap_layers:
            self._cmap_layers[year] = CmapLayer(self.path.parent / f"cmap_vacant_{year}.parquet")
        receipt = self.path.parent / f"cmap_vacant_{year}.json"
        provenance = json.loads(receipt.read_text(encoding="utf-8")) if receipt.exists() else {}
        return {**base, **self._cmap_layers[year].overlap(geometry), "status":"observed",
                "source":provenance.get("source"), "source_sha256":provenance.get("source_sha256")}

    @contextmanager
    def connect(self):
        con = duckdb.connect(str(self.path), read_only=True, config={"threads": 2, "memory_limit": "768MB"})
        try:
            if self._relocated:
                bind_views(con, Path(self.metadata["source_root"]), self._relocated)
            yield con
        finally:
            con.close()

    def search(self, query="", offset=0, combined=False):
        query = query.strip()[:120]
        # Numeric searches accept the printed PIN14 or PIN10, including dashes.
        digits = query.replace("-", "").replace(" ", "")
        if digits.isdigit() and len(digits) == 14:
            digits = digits[:10]
        with self.connect() as con:
            items = rows(con, """SELECT * FROM search_index WHERE
                (?='' OR contains(lower(address),lower(?)) OR contains(plot_id,?) OR contains(member_pins,?))
                AND (NOT ? OR member_count>1) AND NOT list_contains(?,plot_id)
                ORDER BY plot_id LIMIT 51 OFFSET ?""",
                [query, query, query, digits if digits.isdigit() else query, combined,
                 sorted(self.population.excluded_ids) if self.population else [], offset])
        return dict(items=items[:50], has_more=len(items)>50, offset=offset)

    def evidence(self, identity, *, roster_plot=None):
        value = add_class_descriptions(self._evidence(identity, roster_plot=roster_plot))
        if self.reference_geography:
            value = self.reference_geography.apply(value, include_roster_footprints=roster_plot is not None)
        if self.commercial:
            value = self.commercial.apply(value)
        if self.tabular:
            value = self.tabular.apply(value)
        return self.population.apply(value) if self.population else value

    def _evidence(self, identity, *, roster_plot=None):
        if self.bundle:
            prepared = self.bundle.evidence(identity)
            if prepared is not None:
                if self.zoning:
                    prepared = self.zoning.apply(prepared)
                return self.tax_sales.apply(prepared) if self.tax_sales else prepared
        with self.connect() as con:
            plot = rows(con, "SELECT p.*,s.address FROM plots p JOIN search_index s USING(plot_id) WHERE plot_id=?", [identity])
            if not plot and not (roster_plot and roster_plot['plot_id'] == identity and roster_plot['member_pins']):
                raise ValueError("Unknown plot")
            plot = plot[0] if plot else dict(roster_plot)
            pins = plot["member_pins"]
            placeholders = ",".join("?" for _ in pins)
            # Keep original PIN14/card rows. Summing their areas could double-count tiebacks.
            chars = rows(con, f"SELECT * FROM characteristics WHERE _pin10 IN ({placeholders}) ORDER BY try_cast(year AS INTEGER),pin,card", pins)
            universe = rows(con, f'SELECT pin,year,"class",_raw_file,_source_row FROM universe WHERE _pin10 IN ({placeholders}) ORDER BY year,pin', pins)
            values = rows(con, f"SELECT pin,year,certified_bldg,certified_land,mailed_bldg,board_bldg,_raw_file,_source_row FROM \"values\" WHERE _pin10 IN ({placeholders}) ORDER BY year,pin", pins)
            addresses = rows(con, f"SELECT pin,year,prop_address_full,_raw_file,_source_row FROM addresses WHERE _pin10 IN ({placeholders}) ORDER BY year,pin", pins)
            permits = rows(con, f"""SELECT DISTINCT p.id,p.permit_,p.issue_date,p.permit_type,
                p.permit_status,p.permit_milestone,p.work_type,p.work_description,p.reported_cost,
                p.pin_list,p._raw_file,p._source_row FROM city_permits p
                WHERE p.id IN (SELECT id FROM permit_links WHERE pin10 IN ({placeholders}))
                ORDER BY p.issue_date,p.id""", pins)
            assessor_permits = rows(con, f"""SELECT DISTINCT pin,year,permit_number,local_permit_number,
                date_issued,estimated_date_of_completion,status,work_description,job_code_primary,
                improvement_code_1,_raw_file,_source_row FROM assessor_permits
                WHERE _pin10 IN ({placeholders}) ORDER BY date_issued,permit_number""", pins)
            annual = rows(con, """SELECT year,image_id,source_image_id,inference_eligible,
                inference_exclusion_reason,geometry_year,spatial_split,model_fit_role,
                imagery_acquisition_date,imagery_date_precision,geometry_wkb FROM annual WHERE plot_id=? ORDER BY year""", [identity])
            city = rows(con, f"""SELECT pin,property_status,date_of_acquisition,date_of_disposition,
                managing_organization,_raw_file,_source_row FROM city_land
                WHERE _pin10 IN ({placeholders})""", pins)
            exempt = rows(con, f"SELECT pin,year,owner_name,_raw_file,_source_row FROM exempt WHERE _pin10 IN ({placeholders}) ORDER BY year,pin", pins)
            cclba = rows(con, f"SELECT * FROM cclba WHERE left(pin14,10) IN ({placeholders}) ORDER BY transaction_date", pins) if self.metadata.get("cclba_available") else []
        for record in annual:
            record["cmap"] = self.cmap(record["year"], record.pop("geometry_wkb"))
        timeline = assemble_timeline(self.metadata["years"], annual, chars, universe, values,
                                     addresses, permits, assessor_permits)
        return dict(plot=plot, years=timeline, ownership=dict(city=city, exempt=exempt, cclba=cclba),
                    undated_permits=[p for p in permits if source_year(p.get("issue_date")) not in self.metadata["years"]],
                    undated_assessor_permits=[p for p in assessor_permits if source_year(p.get("date_issued")) not in self.metadata["years"]],
                    source_versions=self.metadata["source_versions"], dataset_version=self.metadata["dataset_version"])


def source_year(value):
    try:
        text = str(value).strip()
        if re.fullmatch(r'\d{4}(?:\.0+)?',text):
            year = int(float(text))
        else:
            year = datetime.fromisoformat(text.replace("Z", "+00:00")).year
        return year if 1900 <= year <= 2100 else None
    except (ValueError, TypeError):
        return None


def assemble_timeline(years, annual, characteristics, universe, values, addresses, city, assessor):
    by_year = {int(r["year"]): r for r in annual}
    result = []
    for year in years:
        item = dict(year=year, image_status="pending", score_status="pending", p_vacant=None,
                    annual=by_year.get(year), characteristics=[], universe=[], values=[], addresses=[],
                    city_permits=[], assessor_permits=[])
        item["cmap"] = (item["annual"] or {}).get("cmap", dict(status="plot_geometry_unavailable",
            inventory_year=year, vacant_presence=None, vacant_share=None, residential_vacant_share=None,
            codes=[], features=[]))
        for name, records, date_key in (("characteristics", characteristics, "year"),
                ("universe", universe, "year"), ("values", values, "year"), ("addresses", addresses, "year"),
                ("city_permits", city, "issue_date"), ("assessor_permits", assessor, "date_issued")):
            item[name] = [r for r in records if source_year(r.get(date_key)) == year]
        result.append(item)
    return result


class ConflictError(ValueError):
    pass


class DecisionStore:
    def __init__(self, output, metadata, purpose='hand_label'):
        if purpose not in ('hand_label', 'prediction_review', 'site_state'):
            raise ValueError('Unknown annotation purpose')
        self.output = Path(output).resolve()
        self.output.mkdir(parents=True, exist_ok=True)
        self.db_path = self.output / "decisions.sqlite3"
        self.lock = threading.RLock()
        self.metadata = metadata
        self.purpose = purpose
        with self.connect() as con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS decisions(plot_id TEXT,year INTEGER,annotation TEXT NOT NULL,
                    revision INTEGER NOT NULL,PRIMARY KEY(plot_id,year));
                CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,plot_id TEXT,year INTEGER,
                    before_json TEXT,after_json TEXT,created_at TEXT);
                CREATE TABLE IF NOT EXISTS evidence(sha256 TEXT PRIMARY KEY,payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE IF NOT EXISTS sample_flags(plot_id TEXT PRIMARY KEY,
                    annotation TEXT NOT NULL,revision INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS sample_flag_events(id INTEGER PRIMARY KEY,plot_id TEXT,
                    before_json TEXT,after_json TEXT,created_at TEXT);
            """)
            binding = canonical({k: metadata[k] for k in ("dataset_version", "membership_sha256", "years")})
            previous = con.execute("SELECT value FROM settings WHERE key='dataset'").fetchone()
            if previous and previous[0] != binding:
                raise ValueError("This annotation folder belongs to a different plot membership or year window")
            con.execute("INSERT OR IGNORE INTO settings VALUES ('dataset',?)", [binding])
            previous_purpose = con.execute("SELECT value FROM settings WHERE key='annotation_purpose'").fetchone()
            if previous_purpose and previous_purpose[0] != purpose:
                raise ValueError('This database belongs to the other annotation section')
            if purpose in ('prediction_review', 'site_state'):
                if not previous_purpose and con.execute('SELECT count(*) FROM decisions').fetchone()[0]:
                    raise ValueError('Existing hand labels cannot become prediction reviews')
                con.execute("INSERT OR IGNORE INTO settings VALUES ('annotation_purpose',?)", [purpose])

    @contextmanager
    def connect(self):
        con = sqlite3.connect(self.db_path, timeout=15)
        try:
            with con:
                yield con
        finally:
            con.close()

    def decisions(self, identity=None):
        with self.lock, self.connect() as con:
            query = "SELECT plot_id,year,annotation,revision FROM decisions"
            records = con.execute(query + (" WHERE plot_id=?" if identity else ""), [identity] if identity else []).fetchall()
        return [dict(json.loads(a), plot_id=p, year=y, revision=v) for p,y,a,v in records]

    def progress(self):
        with self.lock, self.connect() as con:
            return dict(reviewed_years=con.execute("SELECT count(*) FROM decisions WHERE json_extract(annotation,'$.vacant') IS NOT NULL").fetchone()[0],
                        reviewed_plots=con.execute("SELECT count(DISTINCT plot_id) FROM decisions WHERE json_extract(annotation,'$.vacant') IS NOT NULL").fetchone()[0])

    def sample_flags(self, identity=None):
        with self.lock, self.connect() as con:
            rows = con.execute("SELECT plot_id,annotation,revision FROM sample_flags" +
                (" WHERE plot_id=?" if identity else ""), [identity] if identity else []).fetchall()
        return {p: dict(json.loads(a), plot_id=p, revision=v) for p, a, v in rows}

    def with_review_context(self, evidence):
        evidence = self.with_plot_observations(evidence)
        identity = evidence['plot']['plot_id']
        return {**evidence, 'plot': {**evidence['plot'],
            'sample_flag': self.sample_flags(identity).get(identity)}}

    def save_sample_flag(self, payload, evidence):
        identity, flagged, revision = (payload.get(k) for k in ('plot_id', 'flagged', 'revision'))
        if identity != evidence['plot']['plot_id'] or type(flagged) is not bool:
            raise ValueError('Expected a known plot and a true/false sample flag')
        if type(revision) is not int or revision < 0:
            raise ValueError('Expected the current flag revision')
        reviewer = payload.get('reviewer', '')
        reason = payload.get('reason', '')
        if not isinstance(reviewer, str) or len(reviewer)>100 or not isinstance(reason, str) or len(reason)>1000:
            raise ValueError('Invalid flag reason or reviewer')
        annotation = dict(flagged=flagged, reason=reason, reviewer=reviewer.strip(),
            updated_at_utc=now(), dataset_version=self.metadata['dataset_version'],
            membership_sha256=self.metadata['membership_sha256'],
            member_pins=evidence['plot']['member_pins'], address=evidence['plot'].get('address', ''),
            role='Plot eligibility review only; never an image label or model predictor')
        with self.lock, self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            old = con.execute('SELECT annotation,revision FROM sample_flags WHERE plot_id=?', [identity]).fetchone()
            if (old[1] if old else 0) != revision:
                raise ConflictError('This sample flag changed in another tab. Reload the plot before saving.')
            # Undo preserves the original reason in the audit record and on subsequent reflagging.
            if not reason and old:
                annotation['reason'] = json.loads(old[0]).get('reason', '')
            encoded = canonical(annotation)
            con.execute('INSERT OR REPLACE INTO sample_flags VALUES (?,?,?)', [identity, encoded, revision+1])
            con.execute('INSERT INTO sample_flag_events(plot_id,before_json,after_json,created_at) VALUES (?,?,?,?)',
                        [identity, old[0] if old else None, encoded, now()])
        return dict(annotation, plot_id=identity, revision=revision+1)

    def training_decisions(self):
        if self.purpose != 'hand_label':
            raise ValueError('Prediction reviews are separate from training labels')
        # One snapshot prevents a concurrent flag from being missed between the two reads.
        with self.lock, self.connect() as con:
            rows = con.execute("""SELECT d.plot_id,d.year,d.annotation,d.revision FROM decisions d
                LEFT JOIN sample_flags f ON d.plot_id=f.plot_id
                WHERE coalesce(json_extract(f.annotation,'$.flagged'),0)=0""").fetchall()
        return [dict(json.loads(a), plot_id=p, year=y, revision=v) for p,y,a,v in rows]

    def export_sample_flags(self):
        stream = io.StringIO(newline='')
        fields = ['plot_id','member_pins','address','flagged','reason','reviewer','updated_at_utc','revision']
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for identity, flag in sorted(self.sample_flags().items()):
            if not flag['flagged']:
                continue
            row = {k: flag.get(k, '') for k in fields}
            row['member_pins'] = '|'.join(row['member_pins'])
            for key, value in row.items():
                if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
                    row[key] = "'" + value
            writer.writerow(row)
        return stream.getvalue().encode('utf-8-sig')

    def with_plot_observations(self, evidence):
        """Attach explicit reviewer context without creating any image labels."""
        path = self.output / 'plot_observations.json'
        if not path.is_file():
            return evidence
        content = path.read_bytes()
        document = json.loads(content)
        if document.get('dataset_version') != self.metadata['dataset_version']:
            raise ValueError('Plot observations belong to another dataset')
        plot = evidence['plot']
        observations = document.get('plots', {}).get(plot['plot_id'], [])
        if not observations:
            return evidence
        if any(row.get('pin10') not in plot['member_pins'] for row in observations):
            raise ValueError('Plot observation does not match a member PIN')
        return {**evidence, 'plot':{**plot, 'reviewer_observations':observations},
                'source_versions':{**evidence['source_versions'], 'reviewer_plot_observations':[
                    dict(file=str(path), sha256=hashlib.sha256(content).hexdigest(),
                         role='Human review context; never a model predictor')]}}

    def save(self, payload, evidence):
        identity = payload.get("plot_id")
        year, vacancy, revision = payload.get("year"), payload.get("vacant"), payload.get("revision")
        if identity != evidence["plot"]["plot_id"] or type(year) is not int or year not in self.metadata["years"]:
            raise ValueError("Unknown plot-year")
        if vacancy is not None and (type(vacancy) is not int or vacancy not in (0, 1)):
            raise ValueError("Vacant must be 1, 0, or null to clear the decision")
        population = evidence['plot'].get('population',{})
        if vacancy is not None and (population.get('excluded') or population.get('rr_excluded')):
            raise ValueError('This plot is excluded from the population: ' + (population.get('reason') or 'Assessor class RR (railroad)'))
        if type(revision) is not int or revision < 0:
            raise ValueError("Expected the current revision")
        notes, reviewer = payload.get("notes", ""), payload.get("reviewer", "")
        if not isinstance(notes, str) or len(notes)>4000 or not isinstance(reviewer,str) or len(reviewer)>100:
            raise ValueError("Invalid notes or reviewer")
        year_evidence = next(r for r in evidence["years"] if r["year"] == year)
        if self.metadata.get("require_image_labels") and vacancy is not None:
            if year_evidence["image_status"] != "available" or not year_evidence.get("image_sha256"):
                raise ValueError("Display the verified image before labeling it")
            if (payload.get("image_id") != (year_evidence["annual"] or {}).get("image_id") or
                    payload.get("displayed_image_sha256") != year_evidence["image_sha256"]):
                raise ValueError("The displayed image identity does not match this decision")
        cmap = year_evidence["cmap"]
        snapshot = canonical(dict(plot=evidence["plot"], year=year_evidence, ownership=evidence["ownership"],
                                  source_versions=evidence["source_versions"], dataset_version=evidence["dataset_version"]))
        checksum = hashlib.sha256(snapshot.encode()).hexdigest()
        annotation = dict(vacant=vacancy, notes=notes, reviewer=reviewer.strip(), reviewed_at_utc=now(),
            evidence_sha256=checksum, dataset_version=evidence["dataset_version"],
            member_pins="|".join(evidence["plot"]["member_pins"]),
            image_id=(year_evidence["annual"] or {}).get("image_id", ""),
            p_vacant=year_evidence["p_vacant"], image_status=year_evidence["image_status"],
            score_status=year_evidence["score_status"],
            assessor_classes="|".join(sorted({r["class"] for r in year_evidence["universe"] if r.get("class")})),
            building_cards=len(year_evidence["characteristics"]), city_permits=len(year_evidence["city_permits"]),
            assessor_permits=len(year_evidence["assessor_permits"]),
            cmap_status=cmap["status"], cmap_inventory_year=cmap["inventory_year"],
            cmap_vacant_presence=cmap["vacant_presence"], cmap_vacant_share=cmap["vacant_share"],
            cmap_residential_vacant_share=cmap["residential_vacant_share"], cmap_vacant_codes="|".join(cmap["codes"]))
        annotation.update(image_sha256=year_evidence.get("image_sha256"),
            model_sha256=year_evidence.get("model_sha256"),annotation_target=year_evidence.get("annotation_target", "legacy_combined_evidence"),
            imagery_acquisition_date=(year_evidence["annual"] or {}).get("imagery_acquisition_date"),
            imagery_date_precision=(year_evidence["annual"] or {}).get("imagery_date_precision"),
            primary_stratum=evidence["plot"].get("selection",{}).get("primary_stratum"),
            spatial_split=(year_evidence["annual"] or {}).get("spatial_split"))
        annotation['annotation_purpose'] = self.purpose
        if self.purpose == 'prediction_review':
            prediction = year_evidence.get('tabular', {})
            probability = prediction.get('p_vacant_tabular')
            if vacancy is not None and probability is None:
                raise ValueError('A frozen prediction is required for prediction review')
            predicted = None if probability is None else int(probability >= .5)
            annotation.update(predicted_vacant=predicted, prediction_p_vacant=probability,
                prediction_model_sha256=prediction.get('tabular_model_sha256'),
                prediction_review_result=None if vacancy is None else 'agree' if vacancy == predicted else 'corrected')
        with self.lock, self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            flag = con.execute("SELECT json_extract(annotation,'$.flagged') FROM sample_flags WHERE plot_id=?", [identity]).fetchone()
            if vacancy is not None and flag and flag[0]:
                raise ValueError('This plot is flagged as outside the sample. Undo the sample flag before labeling.')
            old = con.execute("SELECT annotation,revision FROM decisions WHERE plot_id=? AND year=?", [identity,year]).fetchone()
            if (old[1] if old else 0) != revision:
                raise ConflictError("This year changed in another tab. Reload the plot before saving.")
            con.execute("INSERT OR IGNORE INTO evidence VALUES (?,?)", [checksum,snapshot])
            con.execute("INSERT OR REPLACE INTO decisions VALUES (?,?,?,?)", [identity,year,canonical(annotation),revision+1])
            con.execute("INSERT INTO events(plot_id,year,before_json,after_json,created_at) VALUES (?,?,?,?,?)",
                        [identity,year,old[0] if old else None,canonical(annotation),now()])
        return dict(annotation, plot_id=identity, year=year, revision=revision+1)

    def export(self):
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=EXPORT_FIELDS)
        writer.writeheader()
        for record in sorted(self.decisions(), key=lambda r: (r["plot_id"], r["year"])):
            if record["vacant"] is not None:
                # Escape formula-like user notes when opened in spreadsheet software.
                for key in ("notes", "reviewer"):
                    if record[key].lstrip().startswith(("=", "+", "-", "@")):
                        record[key] = "'" + record[key]
                writer.writerow({k:record.get(k) for k in EXPORT_FIELDS})
        return stream.getvalue().encode("utf-8-sig")


class LocalReviewHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, status, content, kind="application/json; charset=utf-8", download=None, cache_control='no-store'):
        if not isinstance(content, bytes):
            content = canonical(content).encode()
        self.send_response(status)
        for key, value in {"Content-Type":kind, "Content-Length":str(len(content)),
                "Cache-Control":cache_control, "X-Content-Type-Options":"nosniff",
                "Content-Security-Policy":"default-src 'self'; img-src 'self'; style-src 'self'; script-src 'self'; frame-src https://cmap-repos.github.io; frame-ancestors 'none'"}.items():
            self.send_header(key, value)
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{download}"')
        self.end_headers()
        self.wfile.write(content)

    def local_request(self):
        hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        return self.headers.get("Host") in hosts and (not self.headers.get("Origin") or
                self.headers["Origin"] in {"http://"+h for h in hosts})


def make_server(catalog, store, port=8769, review_catalog=None, review_store=None, hand_label_archive=None, site_store=None):
    token = secrets.token_urlsafe(32)
    assets = Path(__file__).parent / "plot_review_web"
    reversal_audit = Path(catalog.metadata['source_root'])/'output/rvr-audit-100'
    cache, lock = {}, threading.RLock()
    shown_images = set()
    from .treated_parcel_review import TreatedParcelReview
    treated_review = TreatedParcelReview(catalog.metadata['source_root'], catalog)
    paired = None
    paired_directory = Path(catalog.metadata['source_root'])/'data/interim/research/paired_review_600_v1'
    if (paired_directory/'READY.json').is_file():
        from .paired_site_review import PairedSiteReview
        paired = PairedSiteReview(catalog.metadata['source_root'], catalog.path)
    audit = None
    cmap_temporal = None
    transition_review = None
    if (Path(catalog.metadata['source_root'])/'data/interim/research/model_transition_comparison_v1/READY.json').is_file():
        from .model_transition_review import ModelTransitionReview
        transition_review = ModelTransitionReview(catalog.metadata['source_root'])
    cmap_temporal_directory = Path(catalog.metadata['source_root'])/'data/interim/research/cmap_temporal_review_400_v1'
    if (cmap_temporal_directory/'READY.json').is_file():
        from .cmap_temporal_review import CmapTemporalReview
        cmap_temporal = CmapTemporalReview(catalog.metadata['source_root'])
    audit_directory = Path(catalog.metadata['source_root'])/'data/interim/research/did_cmap_audit_200_v1'
    comparison_directory = audit_directory.with_name('embedding_disagreement_review_100_v1')
    if (comparison_directory/'READY.json').is_file():
        audit_directory = comparison_directory
    if (audit_directory/'READY.json').is_file():
        from .did_cmap_audit import DidCmapAuditService
        audit = DidCmapAuditService(catalog, audit_directory)
    site = None
    if site_store is not None:
        from .site_state_review import SiteStateService
        if site_store.db_path in {store.db_path, getattr(review_store, 'db_path', None)}:
            raise ValueError('Site-state labels require a separate database')
        site = SiteStateService(catalog, site_store)
    ownership = None
    ownership_directory = Path(catalog.metadata['source_root'])/'data/interim/research/neighbor_owner_review_v1'
    if site and paired and (ownership_directory/'READY.json').is_file():
        from .neighbor_owner_review import NeighborOwnerReview
        ownership = NeighborOwnerReview(catalog.metadata['source_root'], site, paired)
    original_review = None
    original_review_directory = Path(catalog.metadata['source_root'])/'data/interim/research/original_open_land_review_v1'
    if site and paired and (original_review_directory/'READY.json').is_file():
        from .neighbor_owner_review import NeighborOwnerReview
        original_review = NeighborOwnerReview(catalog.metadata['source_root'], site, paired,
            directory_name='original_open_land_review_v1', route='original-review')
    contexts = {'labeling': (catalog, store)}
    if review_catalog is not None and review_store is not None:
        if review_store.purpose != 'prediction_review' or review_store.db_path == store.db_path:
            raise ValueError('Prediction review requires its own annotation database')
        if catalog.bundle and review_catalog.bundle and catalog.bundle.ids & review_catalog.bundle.ids:
            raise ValueError('The new prediction review sample overlaps the labeling sample')
        contexts['review'] = (review_catalog, review_store)
    archive = Path(hand_label_archive).resolve() if hand_label_archive else None
    if archive and not archive.is_relative_to((store.output / 'archives').resolve()):
        raise ValueError('Hand-label archive must belong to the labeling folder')

    def evidence(identity, mode='labeling'):
        catalog, store = contexts[mode]
        if mode == 'review' and identity not in catalog.bundle.ids:
            raise ValueError('Plot is not in this prediction-review sample')
        key = (mode, identity)
        with lock:
            if key not in cache:
                value = catalog.evidence(identity)
                if mode == 'review':
                    for row in value['years']:
                        for field in ('image_url', 'context_url', 'mask_url'):
                            if row.get(field):
                                row[field] = row[field].replace('/api/image', '/api/prediction-review/image')
                if len(cache) >= 32:
                    cache.pop(next(iter(cache)))
                cache[key] = value
            return store.with_review_context(cache[key])

    class Handler(LocalReviewHandler):
        def do_GET(self):
            if not self.local_request():
                return self.send(403, {"error":"Local access only"})
            url = urlsplit(self.path)
            if url.path.startswith('/rvr-audit/'):
                name = url.path[len('/rvr-audit/'):] or 'index.html'
                if not re.fullmatch(r'index\.html|case-\d{3}\.html|audit\.css|(?:audit|permits|prior_crime_sensitivity|pre_entry_comparison)\.csv|images/plot_[a-f0-9]{20}_20\d{2}\.jpg', name):
                    return self.send(404, {'error':'Unknown audit resource'})
                resource = reversal_audit/name
                if not resource.is_file():
                    return self.send(404, {'error':'Audit resource unavailable'})
                mime = {'.html':'text/html; charset=utf-8','.css':'text/css; charset=utf-8',
                        '.csv':'text/csv; charset=utf-8','.jpg':'image/jpeg'}[resource.suffix]
                return self.send(200,resource.read_bytes(),mime)
            if url.path in ('/','/treated-review','/treated-review.js','/treated-review.css') or url.path.startswith('/api/treated-review/'):
                try:
                    return treated_review.get(self,url,token)
                except (ValueError,TypeError,KeyError) as exc:
                    return self.send(400,{'error':str(exc)})
                except (OSError,sqlite3.Error):
                    return self.send(500,{'error':'Could not load the treatment review evidence.'})
            if url.path.startswith('/api/model-transition-review/') or url.path in ('/model-transition-review','/model-transition-review.js','/model-transition-review.css'):
                if not transition_review:
                    return self.send(404, {'error':'The held-out comparison is not prepared'})
                try:
                    return transition_review.get(self,url)
                except (ValueError,TypeError,KeyError) as exc:
                    return self.send(400, {'error':str(exc)})
                except OSError:
                    return self.send(500, {'error':'Could not read the frozen comparison evidence.'})
            if url.path.startswith('/api/cmap-temporal-review/') or url.path in ('/cmap-temporal-review','/cmap-temporal-review.js','/cmap-temporal-review.css'):
                if not cmap_temporal:
                    return self.send(404, {'error':'The CMAP temporal review is still being prepared'})
                try:
                    return cmap_temporal.get(self,url,token)
                except (ValueError,TypeError,KeyError) as exc:
                    return self.send(400,{'error':str(exc)})
                except (OSError,sqlite3.Error):
                    return self.send(500,{'error':'Could not read the retained CMAP review evidence.'})
            if url.path == '/' and original_review and original_review.policy['active']:
                url = url._replace(path='/original-review')
            if url.path == '/original-review' or url.path.startswith('/api/original-review/'):
                if not original_review:
                    return self.send(404, {'error':'The original-batch review is not ready'})
                try:
                    return original_review.get(self, url, token)
                except (ValueError, TypeError, KeyError) as exc:
                    return self.send(400, {'error':str(exc)})
                except (OSError, sqlite3.Error):
                    return self.send(500, {'error':'Could not read the original-batch review evidence.'})
            if url.path == '/' and ownership and ownership.policy['active']:
                url = url._replace(path='/ownership-review')
            if url.path == '/ownership-review' or url.path.startswith('/api/ownership-review/'):
                if not ownership:
                    return self.send(404, {'error':'The neighbor ownership review is not ready'})
                try:
                    return ownership.get(self, url, token)
                except (ValueError, TypeError, KeyError) as exc:
                    return self.send(400, {'error':str(exc)})
                except (OSError, sqlite3.Error):
                    return self.send(500, {'error':'Could not read the neighbor ownership evidence.'})
            if url.path == '/' and paired:
                url = url._replace(path='/paired-review')
            if url.path.startswith('/api/paired-review/') or url.path in ('/paired-review','/paired-review.js','/paired-review.css'):
                if not paired:
                    return self.send(404, {'error':'The paired review is still being prepared'})
                try:
                    return paired.get(self, url, token)
                except (ValueError, TypeError, KeyError) as exc:
                    return self.send(400, {'error':str(exc)})
                except (OSError, sqlite3.Error):
                    return self.send(500, {'error':'Could not read the paired review evidence.'})
            if url.path == '/' and audit and audit.is_comparison:
                url = url._replace(path='/did-cmap')
            if url.path.startswith('/api/did-cmap/') or url.path in ('/did-cmap', '/did-cmap.js', '/did-cmap.css'):
                if not audit:
                    return self.send(404, {'error':'The DiD / CMAP inspection sample is not ready yet'})
                try:
                    return audit.get(self, url, token)
                except (ValueError, TypeError, KeyError) as exc:
                    return self.send(400, {'error':str(exc)})
                except OSError:
                    return self.send(500, {'error':'Could not read the saved inspection sample.'})
            if site and (url.path.startswith('/api/site-state/') or url.path in ('/', '/site-state', '/site-state.js', '/site-state.css', '/site-state-evidence.js')):
                try:
                    return site.get(self, url, token)
                except (ValueError, TypeError, KeyError) as exc:
                    return self.send(400, {'error':str(exc)})
                except (OSError, sqlite3.Error):
                    return self.send(500, {'error':'Could not read the saved site-state pass.'})
            mode = 'review' if url.path.startswith('/api/prediction-review/') else 'labeling'
            if mode not in contexts:
                return self.send(404, {'error':'Prediction review is not ready yet'})
            catalog, store = contexts[mode]
            if mode == 'review':
                url = url._replace(path=url.path.replace('/api/prediction-review/', '/api/', 1))
            query = parse_qs(url.query)
            try:
                if url.path == "/health":
                    return self.send(200, dict(app=VERSION, catalog=str(catalog.path), output=str(store.output),
                        sections={**{key:dict(output=str(s.output),plots=len(c.bundle.ids) if c.bundle else 0) for key,(c,s) in contexts.items()},
                            'treated_review':dict(ready=bool(treated_review.version),plots=len(treated_review.items)),
                            **({'cmap_temporal_review':dict(output=str(cmap_temporal.directory),plots=len(cmap_temporal.items))} if cmap_temporal else {}),
                            **({'model_transition_review':dict(plots=len(transition_review.items),evaluable=transition_review.summary['paired_evaluable_plots'])} if transition_review else {}),
                            **({'paired_review':paired.health()} if paired else {}),
                            **({'ownership_review':ownership.health()} if ownership else {}),
                            **({'original_review':original_review.health()} if original_review else {}),
                            **({'site_state':dict(output=str(site_store.output),plots=len(site_store.roster))} if site else {}),
                            **({'did_cmap':dict(output=str(audit.directory),plots=len(audit.items),
                                surrounding_aerials=bool(audit.surroundings))} if audit else {})}))
                if url.path == "/api/state":
                    return self.send(200, dict(token=token, metadata={**catalog.metadata,
                        'section':mode,'annotation_purpose':store.purpose,'read_only':bool(site and mode=='labeling'), 'hand_label_archive_available':bool(archive)}, progress=store.progress()))
                if url.path == '/api/label-archive':
                    if not archive:
                        raise ValueError('No hand-label archive is configured')
                    return self.send(200, json.loads((archive/'manifest.json').read_text(encoding='utf-8')))
                if url.path == '/api/label-archive-download':
                    if not archive:
                        raise ValueError('No hand-label archive is configured')
                    name=query.get('file',['hand_labels.jsonl'])[0]
                    if name not in ('hand_labels.jsonl','manifest.json','decisions.sqlite3'):
                        raise ValueError('Unknown archive file')
                    kind='application/octet-stream' if name.endswith('.sqlite3') else 'application/json; charset=utf-8'
                    return self.send(200,(archive/name).read_bytes(),kind,'original_'+name)
                if url.path == "/api/queue":
                    if not catalog.bundle:
                        return self.send(200, dict(items=[], total_plots=0, categories=[]))
                    decisions = store.decisions()
                    queue = catalog.bundle.queue(decisions,query.get("q",[""])[0],
                        query.get("category",[""])[0],query.get("remaining",["0"])[0]=="1",
                        sample_flags=store.sample_flags(), flagged_only=query.get('flagged',["0"])[0]=='1')
                    if catalog.tabular:
                        queue = catalog.tabular.filter_queue(queue,decisions,query.get('disagreement',[''])[0])
                    return self.send(200, queue)
                if url.path == '/api/export-comparisons':
                    if not catalog.tabular or not catalog.bundle:
                        raise ValueError('Tabular score comparisons are unavailable')
                    decisions = store.decisions()
                    queue = catalog.bundle.queue(decisions,sample_flags=store.sample_flags())
                    return self.send(200,catalog.tabular.export(queue,decisions),'text/csv; charset=utf-8','review_score_comparisons.csv')
                if url.path == '/api/vacancy-summary':
                    if not catalog.tabular or catalog.tabular.summary is None:
                        raise ValueError('Prepare the annual vacancy summary first')
                    return self.send(200,catalog.tabular.summary)
                if url.path == '/api/vacancy-summary-download':
                    name = query.get('file',[''])[0]
                    if not catalog.tabular or catalog.tabular.summary is None or name not in (
                            'annual_exclude_one_year.csv','annual_all_vacancy.csv','annual_vacancy.png'):
                        raise ValueError('Unknown annual summary download')
                    kind = 'image/png' if name.endswith('.png') else 'text/csv; charset=utf-8'
                    return self.send(200,(catalog.tabular.analysis_path/name).read_bytes(),kind,name)
                if url.path == "/api/image":
                    if not catalog.bundle:
                        raise ValueError("Review images have not been prepared")
                    identity,view=query.get("id",[""])[0],query.get("view",["model"])[0]
                    content,kind=catalog.bundle.image(identity,view)
                    if view=="model":
                        with lock:
                            shown_images.add((mode,identity))
                    return self.send(200,content,kind)
                if url.path == "/api/export-features":
                    if mode == 'review':
                        raise ValueError('Prediction feedback is not a training-label export')
                    if not catalog.bundle:
                        raise ValueError("Tabular review features have not been prepared")
                    return self.send(200,catalog.bundle.export_features(store.training_decisions()),
                        "text/csv; charset=utf-8","reviewed_tabular_features.csv")
                if url.path == "/api/plots":
                    if mode == 'review':
                        raise ValueError('Prediction review uses its frozen 100-plot queue')
                    offset = int(query.get("offset", ["0"])[0])
                    if offset < 0 or offset > 1000000:
                        raise ValueError("Invalid search offset")
                    return self.send(200, catalog.search(query.get("q", [""])[0],offset,query.get("combined",["0"])[0]=="1"))
                if url.path == "/api/plot":
                    identity = query.get("id", [""])[0]
                    return self.send(200, {**evidence(identity,mode), "decisions":store.decisions(identity), 'section':mode})
                if url.path == "/api/export":
                    return self.send(200, store.export(), "text/csv; charset=utf-8", "prediction_reviews.csv" if mode=='review' else "plot_year_decisions.csv")
                if url.path == '/api/export-flags':
                    return self.send(200, store.export_sample_flags(), 'text/csv; charset=utf-8', 'flagged_plots.csv')
                if url.path == "/api/evidence":
                    checksum = query.get("sha256",[""])[0]
                    with store.connect() as con:
                        saved = con.execute("SELECT payload FROM evidence WHERE sha256=?",[checksum]).fetchone()
                    if not saved:
                        raise ValueError("Unknown evidence snapshot")
                    return self.send(200, json.loads(saved[0]))
                files = {"/":("index.html","text/html; charset=utf-8"),
                         "/labeling":("index.html","text/html; charset=utf-8"),
                         "/review":("index.html","text/html; charset=utf-8"),
                         "/vacancy-summary":("summary.html","text/html; charset=utf-8"),
                         "/summary.js":("summary.js","text/javascript; charset=utf-8"),
                         "/app.js":("app.js","text/javascript; charset=utf-8"),
                         "/commercial-evidence.js":("commercial-evidence.js","text/javascript; charset=utf-8"),
                         "/site-state-evidence.js":("site-state-evidence.js","text/javascript; charset=utf-8"),
                         "/style.css":("style.css","text/css; charset=utf-8")}
                if url.path in files:
                    name, kind = files[url.path]
                    return self.send(200, (assets / name).read_bytes(), kind)
                self.send(404, {"error":"Not found"})
            except (ValueError, TypeError) as exc:
                self.send(400, {"error":str(exc)})
            except (OSError, duckdb.Error, sqlite3.Error):
                self.send(500, {"error":"Could not read local evidence. Check that the saved source files are available."})

        def do_POST(self):
            if not self.local_request() or self.headers.get("X-Review-Token") != token:
                return self.send(403, {"error":"Invalid local session"})
            if self.path.startswith('/api/treated-review/'):
                return treated_review.post(self)
            if cmap_temporal and self.path.startswith('/api/cmap-temporal-review/'):
                return cmap_temporal.post(self)
            if original_review and self.path.startswith('/api/original-review/'):
                return original_review.post(self)
            if ownership and self.path.startswith('/api/ownership-review/'):
                return ownership.post(self)
            if paired and self.path.startswith('/api/paired-review/'):
                return paired.post(self)
            if audit and self.path.startswith('/api/did-cmap/'):
                return audit.post(self)
            if site and self.path.startswith('/api/site-state/'):
                return site.post(self)
            mode = 'review' if self.path.startswith('/api/prediction-review/') else 'labeling'
            if mode not in contexts:
                return self.send(404, {'error':'Prediction review is not ready yet'})
            if site and mode == 'labeling':
                return self.send(409, {'error':'Original labels are preserved read-only. Use the fresh site-state labeling section.'})
            catalog, store = contexts[mode]
            route = self.path.replace('/api/prediction-review/', '/api/', 1) if mode == 'review' else self.path
            if route not in ("/api/decision", "/api/sample-flag"):
                return self.send(404, {"error":"Not found"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 20000:
                    raise ValueError("Invalid request size")
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload,dict):
                    raise ValueError("Expected a decision object")
                if route == '/api/sample-flag':
                    saved = store.save_sample_flag(payload, evidence(payload.get('plot_id', ''),mode))
                    return self.send(200, dict(sample_flag=saved))
                if catalog.metadata.get("require_image_labels") and payload.get("vacant") is not None:
                    with lock:
                        displayed=(mode,payload.get("image_id")) in shown_images
                    if not displayed:
                        raise ValueError("Load this image before saving its label")
                    catalog.bundle.image(payload.get("image_id"))
                saved = store.save(payload, evidence(payload.get("plot_id", ""),mode))
                self.send(200, dict(decision=saved, progress=store.progress()))
            except ConflictError as exc:
                self.send(409, {"error":str(exc)})
            except (ValueError, TypeError, KeyError) as exc:
                self.send(400, {"error":str(exc)})
            except (OSError, duckdb.Error, sqlite3.Error):
                self.send(500, {"error":"Save not confirmed. Keep this page open and retry."})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    return server
