"""Build small, independently fetchable map layers from the Chicago paper's frozen inputs."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import numpy as np
import pandas as pd
from pyproj import Transformer
import shapely
from shapely.geometry import shape


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DATA = ROOT / "paper/replication/data"
RESEARCH = ROOT / "data/interim/research"
PORTAL = ROOT / "data/raw/plot_review_geography_v1"
OUT = HERE / "dist/data"
TO_WORLD = Transformer.from_crs(3435, 4326, always_xy=True)
TO_LOCAL = Transformer.from_crs(4326, 3435, always_xy=True)
OWNERS = ["city", "county", "certificate", "private", "other_public", "unresolved"]
COUNTS = ["vacant", "converted", "baseline", "developed", "total", "inventory", "study",
          "studyVacant", "everConverted", "certificateAny"]


def write_asset(path, value):
    """No intermediate uncompressed JSON, even for a large local polygon layer."""
    payload = json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(gzip.compress(payload, compresslevel=7, mtime=0))
    temporary.replace(path)


def projected(geoms, transformer):
    return shapely.transform(geoms, transformer.transform, interleaved=False)


def assign(points, geoms):
    """Use actual (unsimplified) boundaries. Break exact boundary ties by sorted ID."""
    which, where = shapely.STRtree(geoms.values).query(points, predicate="intersects")
    positions = np.full(len(points), len(geoms))
    np.minimum.at(positions, which, where)
    return np.append(geoms.index.to_numpy(dtype=str), "")[positions]


def administrative_geographies():
    with (PORTAL / "ward_rows.json").open() as stream:
        wards = {row["ward"]: shape(row["the_geom"]) for row in json.load(stream)}
    with (PORTAL / "community_rows.json").open() as stream:
        communities = {row["area_numbe"]: shape(row["the_geom"]) for row in json.load(stream)}
    groups = pd.read_parquet(RESEARCH / "homework_v10_full/block_groups/geography.parquet",
                             columns=["block_group_geoid", "geometry_wkb_3435"]).set_index("block_group_geoid")
    geo = {"groups": groups.geometry_wkb_3435.map(shapely.from_wkb).sort_index()}
    for key, shapes in [("wards", wards), ("communities", communities)]:
        ordered = sorted(shapes, key=int)
        geo[key] = pd.Series(projected([shapes[k] for k in ordered], TO_LOCAL), index=ordered)
    return geo


def plot_data(geo):
    panel = pd.read_parquet(ROOT / "output/site-state-v12/parcel_histories_2010_2025.parquet").set_index("plot_id")
    roster = pd.read_parquet(ROOT / "output/vacancy-2025-five-inventories/plots_2025.parquet",
                             columns=["state_2025", "map_status", "certificate_on_any_member"])
    plots = panel.join(roster, how="outer", validate="one_to_one")
    plots["study"] = plots.replacement_history.notna()
    plots["inventory"] = plots.state_2025.notna()
    plots["state"] = plots.state_2025.fillna(plots.replacement_history.str[-1])
    overlap = plots.study & plots.inventory
    assert (plots.state[overlap] == plots.replacement_history.str[-1][overlap]).all()
    plots["vacant"] = plots.state_2025.eq("V")
    plots["studyVacant"] = plots.study & plots.state.eq("V")
    plots["baseline"] = plots.replacement_history.str.startswith("V", na=False)
    plots["total"] = 1
    plots["owner"] = plots.map_status.fillna("")
    plots["certificate"] = plots.certificate_on_any_member.eq(True)
    plots["certificateAny"] = plots.certificate

    # Use the exact construction episodes and the original assignments from the paper.
    episodes = pd.read_csv(ROOT / "output/citywide-shooting-report-v12/parcel_episodes.csv")
    plots["onset"] = episodes.groupby("plot_id").construction_onset.min().reindex(plots.index).fillna(0).astype(int)
    any_conversion = plots.onset.gt(0)
    plots["everConverted"] = any_conversion
    plots["converted"] = plots.state.eq("R") & any_conversion
    plots["developed"] = plots.baseline & any_conversion
    assert len(panel) == 488506 and len(episodes) == 2730 and any_conversion.sum() == 2729
    assert plots.baseline.sum() == 27028 and plots.vacant.sum() == 30499

    footprints = pd.read_parquet(RESEARCH / "cmap_training_sample_v1/annual/plots_2025.parquet",
                                  columns=["plot_id", "pin10", "geometry_wkb", "geometry_year"])
    plots = plots.join(footprints.set_index("plot_id"), validate="one_to_one")
    assert plots.geometry_wkb.notna().all() and plots.pin10.notna().all()
    # Most records have 2025 geometry; sources carry the best available footprint otherwise.
    xys = []
    for chunk in np.array_split(plots.geometry_wkb.to_numpy(), 20):
        pts = shapely.point_on_surface(shapely.from_wkb(chunk))
        xys.append(shapely.get_coordinates(pts))
    coords = np.concatenate(xys)
    assert coords.shape == (len(plots), 2)
    points = shapely.points(coords)
    plots["lon"], plots["lat"] = TO_WORLD.transform(coords[:, 0], coords[:, 1])
    plots["ward"] = assign(points, geo["wards"])
    plots["community"] = assign(points, geo["communities"])
    original = pd.read_csv(DATA / "plot_geography.csv", dtype=str).set_index("plot_id")
    plots["group"] = original.block_group
    # Preserve original paper assignments, including 10 study plots outside the BG panel.
    supplement = ~plots.study
    plots.loc[supplement, "group"] = assign(points[supplement.to_numpy()], geo["groups"])
    plots["group"] = plots.group.fillna("")
    return plots


def incidents(geo):
    """One count per case, with the date and first valid coordinates used in the paper."""
    victims = pd.read_csv(DATA / "shooting_victims.csv", dtype={"block_group": str})
    ordered = victims.sort_values(["event_time", "source_row"])
    dates = ordered.drop_duplicates("case_number").set_index("case_number").event_time
    locations = ordered[ordered.valid_coordinate].drop_duplicates("case_number").set_index("case_number")
    cases = locations.loc[dates.str.startswith("2025").reindex(locations.index)].copy()
    cases["group"] = cases.block_group.fillna("")
    points = projected(shapely.points(cases.longitude, cases.latitude), TO_LOCAL)
    for key, col in [("wards", "ward"), ("communities", "community")]:
        cases[col] = assign(points, geo[key])
    official = pd.read_parquet(ROOT / "output/citywide-shooting-report-v12/treatment_panel.parquet")
    expected = official[official.year.eq(2025)].set_index("block_group_geoid").shootings
    observed = cases.group.value_counts().reindex(expected.index, fill_value=0)
    assert observed.eq(expected).all()
    return cases


def area_name(geoid):
    digits = geoid[5:11]
    tract = str(int(digits[:4]))
    if digits[4:] != "00":
        tract += "." + digits[4:]
    return f"Block group {geoid[-1]}, tract {tract}"


def drawing_rings(geometry, precision=5):
    paths = []
    for polygon in shapely.get_parts(geometry):
        if polygon.geom_type != "Polygon" or polygon.is_empty:
            continue
        for ring in [polygon.exterior, *polygon.interiors]:
            points = np.asarray(ring.coords).round(precision)
            paths.append(points[:-1].tolist())
    return paths


def overview_files(geo, plots, cases):
    city = {key: int(plots[key].sum()) for key in COUNTS}
    city["owners"] = {k: int((plots.owner == k).sum()) for k in OWNERS}
    city["shootings"] = int(cases.group.ne("").sum())
    city["first"] = None
    areas = pd.read_csv(DATA / "community_areas.csv", dtype={"community_area":str}).set_index("community_area")
    groups = pd.read_csv(DATA / "block_groups.csv", dtype=str).set_index("group")
    group_maps = pd.read_csv(DATA / "block_group_maps.csv", dtype=str).set_index("group")
    group_shapes = group_maps.city_wkt.map(shapely.from_wkt)
    first = plots[plots.onset.ne(0)].groupby("group").onset.min().to_dict()
    assert len([v for v in first.values() if 2012 <= v <= 2025]) == 621
    for key, col in [("groups", "group"), ("wards", "ward"), ("communities", "community")]:
        shapes = group_shapes if key == "groups" else geo[key]
        counts = plots.groupby(col)[COUNTS].sum()
        owners = pd.crosstab(plots.loc[plots.vacant, col], plots.loc[plots.vacant, "owner"])
        n_shootings = cases[col].value_counts().to_dict()
        group_lists = {} if key == "groups" else plots.groupby(col).group.unique().to_dict()
        records = []
        for identifier, geometry in shapes.items():
            # Simplification affects display only, at most ~12 m at city scale.
            pilot_ward = key == "wards" and identifier == "27"
            outline = projected(geometry if pilot_ward else shapely.simplify(geometry, 38), TO_WORLD)
            item = {"id":identifier, "rings":drawing_rings(outline, 8 if pilot_ward else 5),
                    "bounds":np.asarray(outline.bounds).round(6).tolist()}
            item.update({k:int(counts.at[identifier, k]) if identifier in counts.index else 0 for k in COUNTS})
            item["owners"] = {k:int(owners.at[identifier, k]) if identifier in owners.index and k in owners else 0
                              for k in OWNERS}
            item["shootings"] = int(n_shootings.get(identifier, 0))
            item["first"] = int(first[identifier]) if key == "groups" and identifier in first else None
            if key == "groups":
                item.update(name=area_name(identifier), community=groups.at[identifier,"community_area"])
            else:
                item["name"] = f"Ward {identifier}" if key == "wards" else areas.at[identifier,"community_name"]
                item["groups"] = sorted(str(i) for i in group_lists.get(identifier, []) if i)
                item["outsidePanel"] = "" in group_lists.get(identifier, [])
            records.append(item)
        write_asset(OUT / (key + ".json.gz"), {"city":city, "areas":records})
        unmatched = plots[plots[col].eq("")][COUNTS].sum().astype(int).to_dict()
        print(key, len(records), "unassigned", unmatched, "unassigned shooting points", n_shootings.get("", 0), flush=True)
    print("city", city, "all certificates on vacant plots", int(plots.certificate.sum()), flush=True)


def packed_rings(wkb, origin):
    # Batch the transformations and ring extraction, then group by plot. Offsets keep
    # submeter parcel precision without repeatedly transmitting long decimal coordinates.
    geometries = projected(shapely.simplify(shapely.from_wkb(wkb), 0.6), TO_WORLD)
    parts, parents = shapely.get_parts(geometries, return_index=True)
    rings, belonging_to = shapely.get_rings(parts, return_index=True)
    xy, ring_numbers = shapely.get_coordinates(rings, return_index=True)
    offset = np.rint((xy - origin) * 1e6).astype(np.int32)
    changes = np.flatnonzero(np.diff(ring_numbers)) + 1
    paths = [[] for _ in geometries]
    for parent, coords in zip(parents[belonging_to], np.split(offset, changes), strict=True):
        paths[parent].append(coords[:-1].ravel().tolist())
    return paths


def detail_files(plots, group_ids):
    group_dir = OUT / "groups"
    group_dir.mkdir(exist_ok=True)
    ordered = plots.assign(is_vacant=plots.vacant, is_home=plots.converted).sort_values(
        ["is_home", "is_vacant", "pin10"], ascending=[False, False, True])
    sizes = []
    for geoid, segment in ordered.groupby("group"):
        origin = np.round([segment.lon.min(), segment.lat.min()], 6)
        boundaries = packed_rings(segment.geometry_wkb.to_numpy(), origin)
        rows = [[r.Index, round(r.lon, 6), round(r.lat, 6), r.state, r.owner, int(r.certificate),
                 int(r.onset), r.ward, r.community, r.pin10, outlines, int(r.inventory), int(r.geometry_year)]
                for r, outlines in zip(segment.itertuples(), boundaries, strict=True)]
        # Outside-panel plots remain accessible to area layers via this separate shard.
        dest = group_dir / ((geoid or "unassigned") + ".json.gz")
        write_asset(dest, {"origin":origin.tolist(), "rows":rows})
        sizes.append(dest.stat().st_size)
    for geoid in set(group_ids) - set(plots.group):
        dest = group_dir / (geoid + ".json.gz")
        write_asset(dest, {"origin":[0, 0], "rows":[]})
        sizes.append(dest.stat().st_size)
    print(f"Detail shards {len(sizes)}. Compressed bytes total {sum(sizes):,}, "
          f"median {int(np.median(sizes)):,}, p95 {np.percentile(sizes,95):,.0f}, largest {max(sizes):,}.")


def main():
    OUT.mkdir(exist_ok=True, parents=True)
    geo = administrative_geographies()
    plots = plot_data(geo)
    cases = incidents(geo)
    overview_files(geo, plots, cases)
    detail_files(plots, geo["groups"].index)


if __name__ == "__main__":
    main()
