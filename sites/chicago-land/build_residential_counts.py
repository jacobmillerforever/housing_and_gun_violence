"""Build the public atlas counts from the released CMAP roster and annual scores."""
import csv
import gzip
import json
import re
from pathlib import Path


SITE = Path(__file__).resolve().parent
DIST = SITE / "dist"
ROSTER = SITE.parents[1] / "paper/replication/data/vacancy_roster_2025.csv"
INVENTORIES = (2010, 2013, 2015, 2020, 2023)


def empty_counts():
    return {"plots": 0, "vacant": [0] * 16, "firstConversions": [0] * 16,
            "developedFromBaseline": 0, "convertedStillHousing": 0}


def add_plot(counts, history, onset):
    counts["plots"] += 1
    for i, state in enumerate(history):
        if state == "V":
            counts["vacant"][i] += 1
    if onset:
        counts["firstConversions"][onset - 2010] += 1
        counts["developedFromBaseline"] += history[0] == "V"
        counts["convertedStillHousing"] += history[-1] == "R"


def build():
    eligible, fixed = {}, set()
    with ROSTER.open(newline="", encoding="utf-8") as source:
        for row in csv.DictReader(source):
            pid = row["plot_id"]
            if row["cmap_2010"] == "1":
                fixed.add(pid)
            if row["rail_excluded"] == "0" and any(row[f"cmap_{y}"] == "1" for y in INVENTORIES):
                eligible[pid] = row["state_2025"]

    layers = {}
    for layer in ("groups", "wards"):
        directory = DIST / "citywide/areas" / layer
        layers[layer] = {p.name.split(".")[0]: empty_counts() for p in sorted(directory.glob("*.json.gz"))}
    city = empty_counts()
    paper = empty_counts()
    supplemental_dates, excluded_review, seen = {}, [], set()
    for path in sorted((DIST / "citywide/plots").glob("*.json.gz")):
        groups = json.loads(gzip.decompress(path.read_bytes()))
        for group, area in groups.items():
            arrivals = dict(area["arrivals"])
            for i, row in enumerate(area["rows"]):
                pid, history = row[0], row[14]
                in_map, in_paper = pid in eligible, pid in fixed
                if (pid in seen or len(history) != 16 or in_map != bool(row[11])
                        or in_paper != bool(row[16]) or (in_map and history[-1] != eligible[pid])):
                    raise ValueError(f"Score and CMAP roster disagree for {pid}")
                seen.add(pid)
                # Same V, zero or more C years, then R sequence as the replication notebook.
                match = re.search("VC*R", history)
                onset = 2011 + match.start() if match else 0
                arrival = 2009 + match.end() if match else 0
                if in_paper:
                    if onset != row[6] or arrival != arrivals.get(i, 0):
                        raise ValueError(f"Conversion dates disagree with the paper for {pid}")
                    add_plot(paper, history, onset)
                if not in_map:
                    if onset:
                        excluded_review.append(pid)
                    continue
                if onset and not in_paper:
                    supplemental_dates[pid] = [onset, arrival]
                add_plot(city, history, onset)
                add_plot(layers["groups"][group], history, onset)
                if row[7]:
                    add_plot(layers["wards"][row[7]], history, onset)
    if seen != fixed.union(eligible) or city["plots"] != len(eligible):
        raise ValueError("The annual scores do not cover the complete map and paper rosters")
    if (city["plots"], city["vacant"][-1], sum(paper["firstConversions"])) != (498193, 30499, 2729):
        raise ValueError("Totals disagree with the published CMAP inventory or paper")
    result = dict(city=city, paper=paper, **layers, supplementalDates=supplemental_dates,
                  excludedReview=sorted(excluded_review))
    dest = DIST / "assets/residential-counts.json.gz"
    data = json.dumps(result, separators=(",", ":"), sort_keys=True).encode()
    dest.write_bytes(gzip.compress(data, compresslevel=9, mtime=0))
    print(f"{city['plots']:,} eligible plots, {sum(city['firstConversions']):,} converted, "
          f"{city['convertedStillHousing']:,} still housing in 2025.")


if __name__ == "__main__":
    build()
