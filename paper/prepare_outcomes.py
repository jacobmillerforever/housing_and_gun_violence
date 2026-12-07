"""Geocode CPD gunshot-injury victims for a new citywide estimate."""

import argparse
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from reproduce import PACKET, digest


def read_victims(path):
    import pandas as pd

    if path.suffix.lower() == ".csv":
        fields = ["UNIQUE_ID", "CASE_NUMBER", "DATE", "LATITUDE", "LONGITUDE", "GUNSHOT_INJURY_I"]
        raw = pd.read_csv(path, usecols=fields, dtype=str)
        raw.index += 1  # The import's one-based source row breaks timestamp ties.
        raw = raw.loc[raw.GUNSHOT_INJURY_I == "YES"]
        lon = pd.to_numeric(raw.LONGITUDE, errors="coerce")
        lat = pd.to_numeric(raw.LATITUDE, errors="coerce")
        return pd.DataFrame(dict(victim_id=raw.UNIQUE_ID, case_number=raw.CASE_NUMBER,
                                 event_time=pd.to_datetime(raw.DATE, format="%m/%d/%Y %I:%M:%S %p"),
                                 source_row=raw.index, longitude=lon, latitude=lat,
                                 valid_coordinate=(lon.abs().between(0, 180, inclusive="right")
                                                   & lat.abs().between(0, 90, inclusive="right"))))
    rename = {"UNIQUE_ID": "victim_id", "CASE_NUMBER": "case_number", "_event_time": "event_time",
              "_source_row": "source_row", "_geometry_valid": "valid_coordinate",
              "_longitude": "longitude", "_latitude": "latitude"}
    frame = pd.read_parquet(path, columns=[*rename, "_is_shooting"]).rename(columns=rename)
    return frame.loc[frame._is_shooting].drop(columns="_is_shooting")


def prepare(victims_path, boundaries, groups_path, through, output):
    import numpy as np
    import pandas as pd
    import shapefile
    import shapely
    from shapely.geometry import shape

    if output.resolve().is_relative_to(PACKET):
        raise ValueError("Choose a destination outside the frozen release.")
    groups = pd.read_csv(groups_path, usecols=["group"], dtype=str).group
    if groups.isna().any() or groups.duplicated().any():
        raise ValueError("Missing or duplicate block groups in the study roster.")
    wanted = set(groups)
    with shapefile.Reader(str(boundaries)) as reader:
        polygons = sorted(
            ((row.record.GEOID, shape(row.shape.__geo_interface__))
             for row in reader.iterShapeRecords() if row.record.GEOID in wanted),
            key=lambda item: item[0],
        )
    ids = np.array([key for key, _ in polygons])
    if len(ids) != len(groups) or set(ids) != wanted:
        raise ValueError("TIGER/Line polygons do not cover the study roster exactly once.")
    tree = shapely.STRtree(shapely.make_valid([polygon for _, polygon in polygons]))
    frame = read_victims(victims_path)
    frame = frame.loc[frame.event_time.dt.year.between(2010, through)].copy()
    frame["case_number"] = frame.case_number.str.strip().str.upper()
    if frame.empty or frame.victim_id.isna().any() or frame.victim_id.duplicated().any():
        raise ValueError("Select prepared victim records with unique victim IDs and dates in the study period.")
    valid = frame.valid_coordinate.fillna(False)
    coords = frame.loc[valid, ["longitude", "latitude"]]
    if not np.isfinite(coords.to_numpy(dtype=float)).all():
        raise ValueError("A victim record marked valid has missing or invalid coordinates.")
    point, match = tree.query(shapely.points(coords.longitude, coords.latitude), predicate="intersects")
    # The published roster resolves a boundary tie to the lowest GEOID.
    indexes = np.full(len(coords), len(ids), dtype=int)
    np.minimum.at(indexes, point, match)
    frame["block_group"] = pd.Series(pd.NA, index=frame.index, dtype="string")
    frame.loc[valid, "block_group"] = np.append(ids, "")[indexes]
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, delete=False) as temp:
        staging = Path(temp.name)
    try:
        columns = ["victim_id", "case_number", "event_time", "source_row",
                   "valid_coordinate", "longitude", "latitude", "block_group"]
        frame.to_csv(staging, columns=columns, index=False, lineterminator="\n")
        staging.replace(output)
    finally:
        staging.unlink(missing_ok=True)
    return dict(rows=len(frame), first_victim=str(frame.event_time.min()), last_victim=str(frame.event_time.max()),
                victim_source_sha256=digest(victims_path), boundaries_sha256=digest(boundaries),
                group_roster_sha256=digest(groups_path), file=str(output), sha256=digest(output))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--victims", required=True, type=Path, help="CPD portal CSV or prepared shooting_victims.parquet")
    parser.add_argument("--boundaries", required=True, type=Path, help="2020 Illinois TIGER/Line block-group ZIP")
    parser.add_argument("--groups", type=Path, default=PACKET / "data/block_groups.csv")
    parser.add_argument("--through", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(prepare(args.victims, args.boundaries, args.groups, args.through, args.output), indent=2))
    except (OSError, KeyError, ValueError, ImportError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
