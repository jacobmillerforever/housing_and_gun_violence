"""Prepare one year's model image extents from a plot_id-keyed boundary layer."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from pyproj import CRS, Transformer
import shapely

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from chicago_infill.parcel_images import chip_bounds
from chicago_infill.plot_context_images import context_bounds
from chicago_infill.local_drive import locked_state


def source_columns(file, column, specified_crs):
    schema = file.schema_arrow
    geo = json.loads((schema.metadata or {}).get(b"geo", b"{}"))
    column = column or geo.get("primary_column")
    if not column:
        column = "geometry_wkb" if "geometry_wkb" in schema.names else "geometry"
    if column not in schema.names or "plot_id" not in schema.names:
        raise ValueError(f"Expected plot_id and a WKB geometry column ({column})")
    descriptor = geo.get("columns", {}).get(column)
    declared = None
    if descriptor:
        if descriptor.get("encoding") != "WKB":
            raise ValueError("Export the plot layer as WKB GeoParquet")
        # GeoParquet's default when crs is absent is OGC:CRS84. Explicit null
        # means the source CRS is unknown and requires the command-line value.
        declared = descriptor.get("crs", "OGC:CRS84")
    if declared is None and specified_crs is None:
        raise ValueError("Supply --crs for an input without a declared geometry CRS")
    source = CRS.from_user_input(declared if declared is not None else specified_crs)
    if specified_crs and not source.equals(CRS.from_user_input(specified_crs), ignore_axis_order=True):
        raise ValueError("--crs conflicts with the GeoParquet coordinate reference system")
    return column, source


def prepare(input_path, release, year, column=None, crs=None):
    file = pq.ParquetFile(input_path)
    column, source = source_columns(file, column, crs)
    target = CRS.from_epsg(3435)
    transformer = None if source.equals(target, ignore_axis_order=True) else Transformer.from_crs(source, target, always_xy=True)
    def to_feet(coords):
        return np.column_stack(transformer.transform(coords[:, 0], coords[:, 1], errcheck=True))
    config = json.loads((ROOT / "config/parcel_image_dataset.json").read_bytes())
    with input_path.open("rb") as stream:
        source_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    fields = [("plot_id", pa.string()), ("year", pa.int32()), ("image_id", pa.string()),
              ("geometry_wkb", pa.binary()), ("geometry_sha256", pa.string()),
              ("geometry_year", pa.int32()), ("image_geometry_basis", pa.string())]
    bounds = ["xmin", "ymin", "xmax", "ymax", "wide_left", "wide_bottom", "wide_side"]
    schema = pa.schema(fields + [(key, pa.float64()) for key in bounds], metadata={
        b"source_sha256": source_hash.encode(), b"source_crs": source.to_string().encode(),
        b"geo": json.dumps({"version":"1.0.0", "primary_column":"geometry_wkb",
            "columns":{"geometry_wkb":{"encoding":"WKB", "crs":target.to_json_dict(),
                                       "geometry_types":["Polygon","MultiPolygon"]}}}).encode()})
    dest = release / "geometry" / f"year_{year}.parquet"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError(f"Year index already exists: {dest}. Choose a new edition.")
    seen = set()
    missing = 0
    with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".parquet.tmp", delete=False) as scratch:
        tmp = Path(scratch.name)
    try:
        with pq.ParquetWriter(tmp, schema, compression="zstd") as writer:
            for batch in file.iter_batches(batch_size=4096, columns=["plot_id", column]):
                rows = []
                for parcel in batch.to_pylist():
                    pid = parcel["plot_id"]
                    if not isinstance(pid, str) or not pid.strip() or pid in seen:
                        raise ValueError(f"Expected a unique, nonempty string plot_id; found {pid!r}")
                    seen.add(pid)
                    row = dict(plot_id=pid, year=year, image_id=f"{pid}_{year}", image_geometry_basis="missing")
                    raw = parcel[column]
                    if raw is not None:
                        footprint = shapely.from_wkb(raw)
                        if transformer:
                            footprint = shapely.transform(footprint, to_feet)
                            raw = shapely.to_wkb(footprint)
                        if (footprint.geom_type not in {"Polygon","MultiPolygon"} or footprint.is_empty or
                                not footprint.is_valid or not np.isfinite(footprint.bounds).all() or footprint.area <= 0):
                            raise ValueError(f"Invalid plot footprint for {pid}")
                        close = chip_bounds(footprint, config)
                        left, bottom, right, _ = context_bounds(footprint)
                        row.update(zip(bounds, (*close, left, bottom, right-left), strict=True))
                        row.update(geometry_wkb=raw, geometry_sha256=hashlib.sha256(raw).hexdigest(),
                                   geometry_year=year, image_geometry_basis="dated_parcel")
                    else:
                        missing += 1
                    rows.append(row)
                writer.write_table(pa.Table.from_pylist(rows, schema=schema))
        if not seen:
            raise ValueError("Input contains no plots")
        with locked_state(dest, busy_message=f"Another process is preparing {dest}."):
            if dest.exists():
                raise FileExistsError(f"Year index already exists: {dest}. Choose a new edition.")
            tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    print(f"Saved {len(seen):,} plots ({missing:,} missing footprints) in {dest}")
    return dest


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--input", type=Path, required=True, help="Dated GeoParquet, or WKB Parquet plus --crs")
    p.add_argument("--year", type=int, required=True)
    p.add_argument("--release", type=Path, required=True, help="Edition directory for geometry/year_YYYY.parquet")
    p.add_argument("--geometry", help="WKB column (default: primary geometry, geometry_wkb, or geometry)")
    p.add_argument("--crs", help="Coordinate reference system if missing from the source, e.g. EPSG:3435")
    args = p.parse_args()
    prepare(args.input, args.release, args.year, args.geometry, args.crs)


if __name__ == "__main__":
    main()
