"""Count Ward 27's shooting cases within its May 2023 boundaries in every year."""
import gzip
import json
from pathlib import Path

import shapely

from build_geo import TO_LOCAL, administrative_geographies, assign, projected
from build_pilot import compact
from build_geo import write_asset
from build_pilot_shootings import incident_records, selected_cases


DIST = Path(__file__).resolve().parent / "dist"
DEST = DIST / "ward27"
YEARS = range(2010, 2026)


def main():
    wards = administrative_geographies()["wards"]
    def in_ward(cases):
        points = projected(shapely.points(cases.longitude, cases.latitude), TO_LOCAL)
        return assign(points, wards) == "27"
    cases = selected_cases(YEARS, in_ward)
    incidents = incident_records(cases)
    totals = cases.year.value_counts().reindex(YEARS, fill_value=0).tolist()
    with gzip.open(DIST / "data/wards.json.gz", "rt") as stream:
        city_record = next(area for area in json.load(stream)["areas"] if area["id"] == "27")
    if city_record["shootings"] != totals[-1]:
        raise ValueError("Ward 27 2025 incident count disagrees with the city map.")
    DEST.mkdir(exist_ok=True)
    release = dict(group="27", firstYear=2010, lastYear=2025, total=len(incidents),
            totals=totals, incidents=incidents, source="https://data.cityofchicago.org/d/gumc-mgzr",
            boundarySource="https://data.cityofchicago.org/d/p293-wvbd",
            description="One distinct police case with a recorded gunshot injury. The earliest listed event dates "
                        "the case. The first valid published coordinate assigns it to the current ward boundary "
                        "(effective May 2023) for every year. Fatal counts use each victim’s homicide classification.")
    compact(DEST / "shootings.json", release)
    write_asset(DEST / "shootings.json.gz", release)
    print(json.dumps(dict(total=len(incidents), totals=totals, fatal=int(cases.fatal.sum()),
                          nonfatal=int(cases.nonfatal.sum()), unknown=int(cases.unknown.sum()))))


if __name__ == "__main__":
    main()
