"""Import immutable local exports and prepare bounded, reproducible crime tables.

Adapted from the supplied shotspotter process_events.py, spatial.py and
process_victims.py: preserve source strings/record provenance, keep duplicate
call records, use nullable points, and classify fatalities at the victim level.
The new implementation uses this repository's Arrow/DuckDB stack and manifests.
"""
import csv
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import numpy as np
import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq
import shapely
from pyproj import CRS

from .crime_sources import DATASETS, CALL_DATE
from .metadata import atomic_json, digest, file_info, now


def quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def column(value):
    return '"' + value.replace('"', '""') + '"'


def connect(root):
    con = duckdb.connect()
    con.execute("SET memory_limit='1GB'")
    con.execute("SET threads=2")
    con.execute("SET preserve_insertion_order=false")
    temp = root / "data/interim/.crime_tmp"
    temp.mkdir(parents=True, exist_ok=True)
    con.execute("SET temp_directory=" + quote(temp.as_posix()))
    return con


def geo_schema(schema):
    geo = {"version": "1.0.0", "primary_column": "geometry", "columns": {
        "geometry": {"encoding": "WKB", "geometry_types": ["Point"],
                     "crs": CRS.from_epsg(4326).to_json_dict()}}}
    return schema.with_metadata({b"geo": json.dumps(geo).encode()})


def headers(paths):
    union = []
    mapping = {}
    for path in paths:
        with path.open(encoding="utf-8-sig", newline="") as f:
            names = next(csv.reader(f))
        if not names or len(names) != len(set(names)) or any(not n or n.startswith("_") or n == "geometry" for n in names):
            raise ValueError(f"Invalid/reserved source headers: {path}")
        mapping[path] = names
        union.extend(n for n in names if n not in union)
    return mapping, union


def copy_verified(source, target, root):
    expected = digest(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if digest(target) != expected:
            raise ValueError(f"Refusing to replace different raw bytes: {target}")
    else:
        temporary = target.with_suffix(target.suffix + ".inprogress")
        shutil.copyfile(source, temporary)
        if digest(temporary) != expected:
            raise ValueError(f"Copy checksum mismatch: {source}")
        temporary.replace(target)
    return {"path": target.relative_to(root).as_posix(), "bytes": target.stat().st_size, "sha256": expected}


def import_bundle(root, bundle):
    root, bundle = root.resolve(), bundle.resolve()
    if not bundle.is_relative_to(root) or bundle == root or bundle.name != "for_abandoned_lots":
        raise ValueError("Import must name the supplied for_abandoned_lots folder inside this workspace")
    paths = sorted(p for p in bundle.rglob("*") if p.is_file())
    if any(p.is_symlink() or p.is_junction() for p in [bundle, *bundle.rglob("*")]):
        raise ValueError("Import contains a symlink/junction; refusing ambiguous provenance")
    raw = bundle / "data/raw"
    expected_dirs = {s["directory"] for s in DATASETS.values()}
    unknown = [p for p in raw.rglob("*") if p.is_file() and p.name != ".gitkeep" and
               (p.relative_to(raw).parts[0] not in expected_dirs or p.suffix.lower() != ".csv")]
    if unknown:
        raise ValueError(f"Unmapped raw files must be reviewed before import: {unknown}")
    run = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%S%f0000")
    audit = dict(run=run, started_at=now(), bundle=bundle.relative_to(root).as_posix(),
                 status="copying", files=[], sources={}, copied_files=[], cleanup={"status": "pending"})
    audit_path = root / f"metadata/crime/imports/{run}.json"
    atomic_json(audit_path, audit)
    copied = {}
    for name, spec in DATASETS.items():
        inputs = sorted((raw / spec["directory"]).glob("*.csv"))
        if not inputs:
            raise ValueError(f"No input CSVs for {name}")
        current = inputs
        if spec.get("latest_snapshot"):
            # Parse dated export suffix, never union overlapping victim snapshots.
            versions = [(datetime.strptime(re.search(r"(\d{8})\.csv$", p.name).group(1), "%Y%m%d"), p) for p in inputs]
            current = [max(versions)[1]]
        rawdir = root / "data/raw" / name / run
        files = []
        for p in inputs:
            info = copy_verified(p, rawdir / p.name, root)
            info["selected_for_preparation"] = p in current
            files.append(info)
            copied[p] = info
            audit["copied_files"].append(info)
        manifest = dict(source=name, run=run, started_at=now(), kind="local_csv", status="copied_pending_preparation",
                        raw_dir=rawdir.relative_to(root).as_posix(), rows=0, files=files,
                        scope={"local_import": True, "inclusion": "All supplied rows; latest victim snapshot only; no date cutoff",
                               "network_download": False, "upstream_completeness": "Not established by a local file import"},
                        raw_geography="Supplied Chicago public-safety exports", selected_raw=[x["path"] for x in files if x["selected_for_preparation"]],
                        observation_unit=spec["unit"], import_audit=audit_path.relative_to(root).as_posix())
        manifest_path = root / f"metadata/manifests/{name}/{run}.json"
        atomic_json(manifest_path, manifest)
        audit["sources"][name] = manifest_path.relative_to(root).as_posix()
        print(f"Copied and verified {name}: {len(inputs)} raw file(s)", flush=True)
    # Keep the small supplied lookups and summaries as provenance; old processed
    # data and the old study's code are inventoried, then removed during cleanup.
    for p in paths:
        rel = p.relative_to(bundle).as_posix()
        if rel.startswith("data/reference/") or rel == "data/README.md" or rel.endswith(".summary.json"):
            info = copy_verified(p, root / "data/raw/crime_import" / run / "provenance" / rel, root)
            copied[p] = info
            audit["copied_files"].append(info)
        if rel.startswith("data/reference/"):
            info = copy_verified(p, root / "config/crime_reference" / p.name, root)
            audit["copied_files"].append(info)
        action = "preserved_raw_or_reference" if p in copied else (
            "replaced_by_new_preparation" if rel.startswith("data/processed/") else "removed_original_code_or_artifact")
        audit["files"].append(dict(original_path=rel, bytes=p.stat().st_size,
                                   sha256=copied[p]["sha256"] if p in copied else digest(p), disposition=action,
                                   preserved_path=copied[p]["path"] if p in copied else None))
    audit.update(status="copied_verified", finished_at=now())
    atomic_json(audit_path, audit)
    atomic_json(root / "metadata/crime/import_latest.json", {"path": audit_path.relative_to(root).as_posix(), "run": run})
    return audit


def transform(batch, names, spec, source_file, offset, con, outdoor):
    table = pa.Table.from_batches([batch])
    table = pa.table({n: table[n] if n in table.column_names else pa.nulls(len(table), pa.string()) for n in names})
    # Assign provenance before SQL; a parallel scan may change output order.
    table = table.append_column("_source_file", pa.array([source_file] * len(table)))
    table = table.append_column("_source_row", pa.array(range(offset + 1, offset + len(table) + 1), type=pa.int64()))
    con.register("batch_input", table)
    date_expr = f"try_strptime({column(spec['date'])}, {quote(spec['date_format'])})"
    fields = ["*", f"nullif(trim({column(spec['identifier'])}), '') AS _event_id",
              f"{date_expr} AS _event_time", f"date_trunc('month', {date_expr})::DATE AS _month"]
    if spec.get("district"):
        d = column(spec["district"])
        fields.append(f"CASE WHEN regexp_full_match(trim({d}), '[0-9]{{1,3}}') AND try_cast({d} AS INTEGER) BETWEEN 1 AND 25 THEN lpad(cast(try_cast({d} AS INTEGER) AS VARCHAR),3,'0') END AS _district")
    else:
        fields.append("NULL::VARCHAR AS _district")
    fields.append(f"nullif(trim({column(spec['category'])}), '') AS _category" if spec.get("category") else "NULL::VARCHAR AS _category")
    if spec["directory"] == "CANA_cfs":
        for original, added in [("CallReceived", "_received_at"), ("CallEntered", "_entered_at"), ("Dispatched", "_dispatched_at"), ("Onscene", "_onscene_at")]:
            fields.append(f"try_strptime({column(original)}, {quote(CALL_DATE)}) AS {added}")
    if spec.get("longitude"):
        fields += [f"try_cast({column(spec['longitude'])} AS DOUBLE) AS _longitude",
                   f"try_cast({column(spec['latitude'])} AS DOUBLE) AS _latitude"]
    if spec["directory"] == "shooting_and_homicide_victims":
        labels = ','.join(quote(x) for x in outdoor) or "NULL"
        fields += ["GUNSHOT_INJURY_I = 'YES' AS _is_shooting", "VICTIMIZATION_PRIMARY = 'HOMICIDE' AS _fatal",
                   f"regexp_replace(upper(trim(LOCATION_DESCRIPTION)), '\\s+', ' ', 'g') IN ({labels}) AS _explicitly_outdoor"]
    result = con.execute("SELECT " + ",".join(fields) + " FROM batch_input").to_arrow_table()
    con.unregister("batch_input")
    if spec.get("longitude"):
        x = result["_longitude"].to_numpy(zero_copy_only=False)
        y = result["_latitude"].to_numpy(zero_copy_only=False)
        valid = np.isfinite(x) & np.isfinite(y) & (np.abs(x) <= 180) & (np.abs(y) <= 90) & (x != 0) & (y != 0)
        geometries = np.empty(len(x), dtype=object)
        geometries[:] = None
        geometries[valid] = shapely.to_wkb(shapely.points(x[valid], y[valid]))
        result = result.append_column("geometry", pa.array(geometries, type=pa.binary()))
        result = result.append_column("_geometry_valid", pa.array(valid))
        result = result.cast(geo_schema(result.schema))
    return result


def sql_export(con, query, path, root, spatial=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".parquet.tmp")
    reader = con.execute(query).to_arrow_reader(batch_size=65000)
    schema = geo_schema(reader.schema) if spatial else reader.schema
    count = 0
    with pq.ParquetWriter(tmp, schema, compression="zstd") as writer:
        for batch in reader:
            writer.write_batch(batch)
            count += len(batch)
    if pq.read_metadata(tmp).num_rows != count:
        raise ValueError("Export row count mismatch")
    tmp.replace(path)
    return {**file_info(path, root), "rows": count}


def profile(con, path, spec):
    con.execute("CREATE OR REPLACE VIEW records AS SELECT * FROM read_parquet(" + quote(path.as_posix()) + ")")
    geom = "count(*) FILTER (WHERE NOT _geometry_valid)" if spec.get("longitude") else "NULL"
    fields = "count(*), count(*) FILTER(WHERE _event_id IS NULL), count(DISTINCT _event_id), min(_event_time), max(_event_time), count(*) FILTER(WHERE _event_time IS NULL), count(*) FILTER(WHERE _district IS NULL), " + geom
    row = con.execute("SELECT " + fields + " FROM records").fetchone()
    result = dict(zip(["rows", "missing_identifiers", "distinct_identifiers", "date_min", "date_max", "unparsed_or_missing_time", "missing_or_invalid_district", "missing_geometry"], row))
    for k in ("date_min", "date_max"):
        result[k] = result[k].isoformat() if result[k] else None
    result["repeated_identifier_rows"] = row[0] - row[1] - row[2]
    result["rows_by_year"] = con.execute("SELECT year(_event_time), count(*) FROM records GROUP BY 1 ORDER BY 1").fetchall()
    result["date_field"] = spec["date"]
    if spec["directory"] == "CANA_cfs":
        result["call_timestamp_missing_or_invalid"] = dict(zip(["CallReceived", "CallEntered", "Dispatched", "Onscene"],
            con.execute("SELECT " + ','.join(f"count(*) FILTER(WHERE {c} IS NULL)" for c in ("_received_at", "_entered_at", "_dispatched_at", "_onscene_at")) + " FROM records").fetchone()))
        result["valid_points_with_more_than_two_decimals"] = con.execute("SELECT count(*) FROM records WHERE _geometry_valid AND (abs(_longitude*100-round(_longitude*100))>1e-7 OR abs(_latitude*100-round(_latitude*100))>1e-7)").fetchone()[0]
    return result


def prepare_source(root, manifest_path, con, outdoor):
    m = json.loads(manifest_path.read_text(encoding="utf8"))
    name, run = m["source"], m["run"]
    spec = DATASETS[name]
    # A local import's completeness means all selected file records, not all
    # upstream incidents. Rebuild only after verifying immutable source hashes.
    for f in m["files"]:
        if f["path"].startswith(m["raw_dir"] + "/") and digest(root / f["path"]) != f["sha256"]:
            raise ValueError("Raw checksum mismatch: " + f["path"])
    inputs = [root / p for p in m["selected_raw"]]
    mapping, names = headers(inputs)
    for p, h in mapping.items():
        required = {spec[k] for k in ("identifier", "date", "district", "category", "longitude", "latitude") if k in spec}
        if not required.issubset(h):
            raise ValueError(f"Missing source columns in {p}: {required - set(h)}")
    path = root / f"data/interim/{name}/{run}/records.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".parquet.tmp")
    writer = None
    counts = []
    try:
        for p in inputs:
            rows = 0
            reader = pacsv.open_csv(p, read_options=pacsv.ReadOptions(block_size=8 * 1024 * 1024),
                                   parse_options=pacsv.ParseOptions(newlines_in_values=True),
                                   convert_options=pacsv.ConvertOptions(column_types={n: pa.string() for n in mapping[p]}, strings_can_be_null=False, null_values=[]))
            for batch in reader:
                table = transform(batch, names, spec, p.relative_to(root).as_posix(), rows, con, outdoor)
                if writer is None:
                    writer = pq.ParquetWriter(temporary, table.schema, compression="zstd")
                writer.write_table(table)
                rows += len(batch)
                if rows % 1_000_000 < len(batch):
                    print(f"  {name}: {rows:,} records streamed", flush=True)
            counts.append({"path": p.relative_to(root).as_posix(), "rows": rows})
            print(f"Prepared {name}: {p.name}: {rows:,} rows", flush=True)
    finally:
        if writer:
            writer.close()
    if writer is None or pq.read_metadata(temporary).num_rows != sum(c["rows"] for c in counts):
        raise ValueError("Source-to-Parquet row count mismatch")
    temporary.replace(path)
    stats = profile(con, path, spec)
    m["files"] = [f for f in m["files"] if not f["path"].endswith(".parquet")] + [file_info(path, root)]
    m.update(status="complete_for_scope", rows=stats["rows"], finished_at=now(), source_file_counts=counts,
             quality=stats, schema_columns=[{"name": n, "type": "string"} for n in names],
             time_semantics=f"Local naive {spec['date']}; no timezone conversion or fallback")
    if name == "calls_for_service":
        months = sorted({re.search(r"_(\d{2})(\d{4})", p.name).group(2) + '-' + re.search(r"_(\d{2})(\d{4})", p.name).group(1) for p in inputs})
        m["supplied_release_months"] = months
    atomic_json(manifest_path, m)
    atomic_json(root / f"metadata/schemas/{name}/{run}.json", {"source": name, "columns": m["schema_columns"], "prepared_schema": str(pq.read_schema(path))})
    return m, path


def monthly(con, table, path, root):
    return sql_export(con, f"""SELECT date_trunc('month',_event_time)::DATE AS month,
        _district AS district, _category AS category, count(*) AS record_count,
        count(DISTINCT _event_id) AS distinct_nonmissing_ids,
        count(*) FILTER(WHERE _event_id IS NULL) AS missing_id_records
        FROM {table} GROUP BY 1,2,3 ORDER BY 1,2,3""", path, root)


def call_event_query():
    attributes = ["_event_time", "_received_at", "_district", "_category", "geometry"]
    consensus = []
    for c in attributes:
        consensus += [f"CASE WHEN count(DISTINCT {c})=1 THEN min({c}) END AS {c}",
                      f"count(DISTINCT {c})>1 AS {c.lstrip('_')}_conflict",
                      f"count(*) FILTER(WHERE {c} IS NULL) AS {c.lstrip('_')}_missing_records"]
    return "SELECT _event_id, CASE WHEN _event_id IS NULL THEN _source_file||':'||_source_row END AS _missing_id_record_key, count(*) AS _record_count," + ','.join(consensus) + " FROM records GROUP BY 1,2"


def prepare(root, run=None):
    pointer = json.loads((root / "metadata/crime/import_latest.json").read_text())
    run = run or pointer["run"]
    audit_path = root / f"metadata/crime/imports/{run}.json"
    audit = json.loads(audit_path.read_text(encoding="utf8"))
    with (root / "config/crime_reference/outdoor_locations.csv").open(encoding="utf-8-sig", newline="") as f:
        outdoor = [' '.join(row["location_description"].upper().split()) for row in csv.DictReader(f)]
    con = connect(root)
    output = root / f"data/interim/research/crime/{run}"
    results = dict(run=run, started_at=now(), status="preparing", sources={}, derivatives=[],
                   import_audit=audit_path.relative_to(root).as_posix(),
                   code=[file_info(Path(__file__), root), file_info(Path(__file__).with_name("crime_sources.py"), root)],
                   references=[file_info(root / "config/crime_reference/outdoor_locations.csv", root)],
                   versions={"duckdb": duckdb.__version__, "pyarrow": pa.__version__, "shapely": shapely.__version__})
    for name, relative in audit["sources"].items():
        m, path = prepare_source(root, root / relative, con, outdoor)
        results["sources"][name] = {"manifest": relative, "records": file_info(path, root), "quality": m["quality"],
                                    "unit": m["observation_unit"], "release_months": m.get("supplied_release_months")}
        results["derivatives"].append({"name": name + "_monthly", **monthly(con, "records", output / f"{name}_monthly.parquet", root)})
        if name == "calls_for_service":
            events = sql_export(con, call_event_query(), output / "calls_for_service_events.parquet", root, spatial=True)
            results["derivatives"].append({"name": "calls_for_service_events", **events})
            con.execute("CREATE OR REPLACE VIEW events AS SELECT * FROM read_parquet(" + quote((root / events["path"]).as_posix()) + ")")
            results["call_events"] = dict(zip(["events", "represented_records", "time_conflicts", "received_time_conflicts", "district_conflicts", "type_conflicts", "geometry_conflicts"], con.execute("SELECT count(*),sum(_record_count),count(*) FILTER(WHERE event_time_conflict),count(*) FILTER(WHERE received_at_conflict),count(*) FILTER(WHERE district_conflict),count(*) FILTER(WHERE category_conflict),count(*) FILTER(WHERE geometry_conflict) FROM events").fetchone()))
            if results["call_events"]["represented_records"] != m["rows"]:
                raise ValueError("CFS event index failed to reconcile to source records")
            results["derivatives"].append({"name": "calls_for_service_events_monthly", **monthly(con, "events", output / "calls_for_service_events_monthly.parquet", root)})
        if name == "shooting_homicide_victims":
            shooting = sql_export(con, "SELECT * FROM records WHERE _is_shooting", output / "shooting_victims.parquet", root, spatial=True)
            results["derivatives"].append({"name": "shooting_victims", **shooting})
            results["shooting_victims"] = dict(zip(["rows", "fatal_victims", "explicitly_outdoor", "missing_time"], con.execute("SELECT count(*),count(*) FILTER(WHERE _fatal),count(*) FILTER(WHERE _explicitly_outdoor),count(*) FILTER(WHERE _event_time IS NULL) FROM records WHERE _is_shooting").fetchone()))
            results["shooting_rows_by_year_and_fatal"] = con.execute("SELECT year(_event_time),_fatal,count(*) FROM records WHERE _is_shooting GROUP BY 1,2 ORDER BY 1,2").fetchall()
            results["derivatives"].append({"name": "shooting_victims_monthly", **sql_export(con, """SELECT _month AS month,_district AS district,count(*) AS victims,
                count(*) FILTER(WHERE _fatal) AS fatal_victims,count(*) FILTER(WHERE _explicitly_outdoor) AS explicitly_outdoor_victims,
                count(DISTINCT nullif(trim(CASE_NUMBER),'')) AS distinct_nonmissing_cases
                FROM records WHERE _is_shooting GROUP BY 1,2 ORDER BY 1,2""", output / "shooting_victims_monthly.parquet", root)})
        atomic_json(root / f"metadata/crime/runs/{run}.json", results)
    con.close()
    results.update(status="complete_for_supplied_files", finished_at=now())
    atomic_json(root / f"metadata/crime/runs/{run}.json", results)
    atomic_json(root / "metadata/crime/latest.json", results)
    write_report(root, results)
    return results


def validate_crime(root):
    """Independently reconcile IDs, raw file counts, schemas and output totals."""
    pointer = root / "metadata/crime/latest.json"
    if not pointer.exists():
        return {"passed": True, "status": "not_imported", "issues": []}
    result = json.loads(pointer.read_text(encoding="utf8"))
    audit = json.loads((root / result["import_audit"]).read_text(encoding="utf8"))
    issues = []
    con = connect(root)
    checked = 0
    for f in audit["copied_files"] + result["derivatives"] + [s["records"] for s in result["sources"].values()]:
        path = root / f["path"]
        if not path.exists() or digest(path) != f["sha256"]:
            issues.append("Missing/checksum mismatch: " + f["path"])
        elif f["path"].endswith(".parquet") and "rows" in f and pq.read_metadata(path).num_rows != f["rows"]:
            issues.append("Row count mismatch: " + f["path"])
        checked += 1
    for name, s in result["sources"].items():
        m = json.loads((root / s["manifest"]).read_text(encoding="utf8"))
        path = root / s["records"]["path"]
        if not path.exists():
            continue
        schema = pq.read_schema(path)
        if any(schema.field(c["name"]).type != pa.string() for c in m["schema_columns"]):
            issues.append("Source string types changed: " + name)
        con.execute("CREATE OR REPLACE VIEW records AS SELECT * FROM read_parquet(" + quote(path.as_posix()) + ")")
        got = {r[0]: r[1:] for r in con.execute("SELECT _source_file,count(*),count(DISTINCT _source_row),min(_source_row),max(_source_row) FROM records GROUP BY 1").fetchall()}
        for f in m["source_file_counts"]:
            with (root / f["path"]).open(encoding="utf-8-sig", newline="") as handle:
                reader = csv.reader(handle)
                next(reader)
                count = sum(1 for _ in reader)
            if count != f["rows"] or got.get(f["path"]) != (count, count, 1, count):
                issues.append("Raw CSV / source-row reconciliation: " + f["path"])
        derived = next(d for d in result["derivatives"] if d["name"] == name + "_monthly")
        total = con.execute("SELECT sum(record_count) FROM read_parquet(?)", [str(root / derived["path"])]).fetchone()[0]
        if total != m["rows"]:
            issues.append("Monthly count reconciliation: " + name)
    event = next(d for d in result["derivatives"] if d["name"] == "calls_for_service_events")
    event_rows, represented, unique = con.execute("SELECT count(*),sum(_record_count),count(DISTINCT _event_id) FROM read_parquet(?)", [str(root / event["path"])]).fetchone()
    cq = result["sources"]["calls_for_service"]["quality"]
    if represented != cq["rows"] or unique != cq["distinct_identifiers"] or event_rows != cq["distinct_identifiers"] + cq["missing_identifiers"]:
        issues.append("Distinct call event reconciliation")
    event_monthly = next(d for d in result["derivatives"] if d["name"] == "calls_for_service_events_monthly")
    if con.execute("SELECT sum(record_count) FROM read_parquet(?)", [str(root / event_monthly["path"])]).fetchone()[0] != event_rows:
        issues.append("Call event monthly reconciliation")
    shooting = next(d for d in result["derivatives"] if d["name"] == "shooting_victims")
    bad = con.execute("SELECT count(*) FROM read_parquet(?) WHERE GUNSHOT_INJURY_I <> 'YES' OR _fatal IS DISTINCT FROM (VICTIMIZATION_PRIMARY='HOMICIDE')", [str(root / shooting["path"])]).fetchone()[0]
    if bad:
        issues.append("Shooting victim definition mismatch")
    victim_records = root / result["sources"]["shooting_homicide_victims"]["records"]["path"]
    expected_victims, expected_fatal = con.execute("SELECT count(*),count(*) FILTER(WHERE VICTIMIZATION_PRIMARY='HOMICIDE') FROM read_parquet(?) WHERE GUNSHOT_INJURY_I='YES'", [str(victim_records)]).fetchone()
    shooting_monthly = next(d for d in result["derivatives"] if d["name"] == "shooting_victims_monthly")
    monthly_victims, monthly_fatal = con.execute("SELECT sum(victims),sum(fatal_victims) FROM read_parquet(?)", [str(root / shooting_monthly["path"])]).fetchone()
    if (monthly_victims, monthly_fatal) != (expected_victims, expected_fatal) or shooting["rows"] != expected_victims:
        issues.append("Shooting subset/monthly reconciliation")
    con.close()
    report = {"at": now(), "run": result["run"], "passed": not issues, "files_checked": checked, "issues": issues}
    atomic_json(root / "metadata/crime/validation.json", report)
    print("Crime integrity:", "PASS" if not issues else "FAIL", issues, flush=True)
    return report


def write_report(root, results):
    lines = ["# Local crime and public-safety data", "", "All files were imported locally from `for_abandoned_lots/data` and rebuilt with adapted code from `for_abandoned_lots/src/shotspotter`. No network acquisition was needed. Completeness means every record in the selected supplied files; upstream reporting completeness is unknown.", "",
             "| Dataset | Records | Observed dates | Missing geometry | Repeated ID rows |", "|---|---:|---|---:|---:|"]
    for name, s in results["sources"].items():
        q = s["quality"]
        lines.append(f"| {name} | {q['rows']:,} | {q['date_min']} through {q['date_max']} | {q['missing_geometry'] if q['missing_geometry'] is not None else 'not supplied'} | {q['repeated_identifier_rows']:,} |")
    lines += ["", "## Reproduce and query", "", "```text", "uv run infill crime prepare", "uv run infill crime validate", "uv run infill crime notebook", "```", "",
              "`prepare` rebuilds from preserved raw copies after the imported folder has been deleted. `metadata/crime/latest.json` lists exact paths, source hashes, quality diagnostics, release months and output checksums. The standard `infill status`, `infill validate` and DuckDB `inspection.connection(root)` also include these sources.", "",
              "The executed notebook is `notebooks/02_crime_inventory.ipynb`. Raw files are in `data/raw/<source>/<import-run>/`; full record files are in `data/interim/<source>/<import-run>/records.parquet`. Analysis files are:", ""]
    lines += [f"- `{d['path']}` ({d['rows']:,} rows)." for d in results["derivatives"]]
    lines += ["", "## Preparation rules", "",
              "All original columns remain strings, including empty strings, IDs and dates. An absent source column is null. Added `_source_file` and `_source_row` identify the exact raw CSV and 1-based data-record number. CSV quoting and multiline records are parsed strictly. Malformed or missing times and locations remain in the files.", "",
              "Added `_event_time` is local naive time; `_month` is its calendar month. No timezone conversion is performed. Crimes use Date; calls use CallEntered; alerts and victims use DATE; arrests use ARREST DATE. Calls additionally parse CallReceived, Dispatched and Onscene separately; missing CallReceived is never replaced by CallEntered. Monthly tables retain null time/district/category groups and count observed records only. They do not create zero-filled months or population rates.", "",
              "`_district` normalizes numeric source district values 1–25 to three characters, retaining historic district numbers; invalid/missing values are null. District boundaries and definitions can change. `_category` is the source primary/event/victimization label with outer whitespace removed. Original labels remain unchanged.", "",
              "Points use original longitude/latitude as WGS84, with missing, nonnumeric, zero and globally out-of-range pairs assigned null geometry. GeoParquet 1.0 WKB metadata declares EPSG:4326. CFS WGS84 is an assumption inherited from the supplied code and degree-valued XCoord/YCoord. CFS points have only two decimal places; victim locations are described as displaced in the supplied documentation. These are unsuitable for exact parcel assignment. Arrest data has no supplied location; no crime-case geography is inferred.", "",
              "## Calls and victim snapshots", "",
              "CFS record files preserve repeated EventNumber values, which can represent multiple units/dispatches. The event index has one row per nonblank event ID; missing IDs would each remain a separate row. Each attribute takes the sole agreed nonmissing value; conflicting times, district, type or coordinate pair become null and have conflict flags. Missing-record counts remain visible even if a consensus exists. `_record_count` reconciles the index to raw records. Event-month counts use consensus CallEntered; time conflicts enter the null-month bucket. No arbitrary first unit or earliest response is selected.", "",
              f"Event-index diagnostics: `{json.dumps(results['call_events'], sort_keys=True)}`. Supplied CFS release months are enumerated in the manifest; observed minimum/maximum dates do not prove coverage between them. Distinct IDs in record-level month/category cells need not sum to a global distinct-event total; use the separate event-month table for that unit.", "",
              "Both victim exports are preserved; only the newest dated filename is prepared. Older and newer snapshots are never unioned. The full latest victim file includes homicides and nonfatal shootings. The shooting derivative uses exact GUNSHOT_INJURY_I == 'YES' across all supplied years. `_fatal` uses VICTIMIZATION_PRIMARY == 'HOMICIDE', retaining each victim; case numbers are not victim identifiers. Unlike the old study, this preparation has no 2010 cutoff. `_explicitly_outdoor` uses the supplied reviewed location lookup after whitespace/case normalization; false does not establish an indoor location.", "",
              f"Shooting derivative diagnostics: `{json.dumps(results['shooting_victims'], sort_keys=True)}`.", "",
              "Inspect `shooting_rows_by_year_and_fatal` in the run metadata before comparing periods. In this supplied snapshot, the pre-2010 shooting rows are all fatal victims; nonfatal shooting observations begin in 2010. A changing fatal/nonfatal reporting scope makes a pooled 1991-onward lethality series misleading. All rows are retained so a subsequent analysis can define an explicit coverage window.", "",
              "The imported district rollout and charge lookups remain as labeled reference material in `config/crime_reference/`; only outdoor_locations.csv is used here. The old study's treatment flags, proximity matching, selected firearm-arrest sample and causal estimators are outside this basic preparation. The complete arrest raw and prepared records remain available for a separately defined study.", "",
              "## Provenance and cleanup", "",
              "The import audit inventories every pasted file by relative path, byte count and SHA-256, including replaced processed files and removed code. Original raw CSVs, small original summaries/README and references are copied and checked before cleanup. Supplied summaries describe the prior study and are provenance only, not results of this pipeline. New preparation runs from the retained raw files. The cleanup audit is updated after the pasted folder is removed; no unrelated workspace directory is targeted.", ""]
    (root / "docs/crime_data.md").write_text('\n'.join(lines), encoding="utf8")


def notebook(root):
    import os
    import nbformat
    from nbclient import NotebookClient
    md, code = nbformat.v4.new_markdown_cell, nbformat.v4.new_code_cell
    cells = [md("# Crime and public-safety inventory\n\nRebuilt from preserved local exports. Counts describe supplied files, not proven reporting completeness. No causal estimates or parcel-level location assignment."),
             code("from pathlib import Path\nimport json\nfrom chicago_infill.inspection import connection\nroot=Path.cwd()\nif not (root/'config/sources.yaml').exists(): root=root.parent\nm=json.loads((root/'metadata/crime/latest.json').read_text(encoding='utf8'))\ncon=connection(root)\nfor name,s in m['sources'].items():\n    print(name,s['unit'])\n    print(s['quality'])"),
             md("## Monthly records and events\n\nCalls use CallEntered for calendar coverage. Received, dispatch and on-scene times remain separate. Null calendar groups remain visible; missing months are not imputed as zeros."),
             code("for d in m['derivatives']:\n    print(d['name'],d['rows'],d['path'])\n    if d['name'] in ('crimes_monthly','calls_for_service_events_monthly','shooting_victims_monthly'):\n        print(con.execute('SELECT * FROM read_parquet(?) LIMIT 8',[str(root/d['path'])]).fetchall())\nprint('Call event conflicts:',m['call_events'])\nprint('CFS release months:',m['sources']['calls_for_service']['release_months'])"),
             md("## Source definitions and validation\n\nCrime records, calls, acoustic alerts, arrests and victims are different units and should not be added together. The newest victim snapshot is selected explicitly. CFS coordinates are coarse; other source locations may be displaced."),
             code("print('Shooting victims:',m['shooting_victims'])\nprint(json.loads((root/'metadata/crime/validation.json').read_text()))\nprint((root/'docs/crime_data.md').read_text(encoding='utf8'))\ncon.close()")]
    nb = nbformat.v4.new_notebook(cells=cells, metadata={"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"}})
    os.environ.setdefault("JUPYTER_RUNTIME_DIR", str(root / "metadata/jupyter-runtime"))
    os.environ.setdefault("IPYTHONDIR", str(root / "metadata/ipython"))
    NotebookClient(nb, timeout=1200, kernel_name="python3", resources={"metadata": {"path": str(root)}}).execute()
    path = root / "notebooks/02_crime_inventory.ipynb"
    nbformat.write(nb, path)
    print("Executed", path, flush=True)
