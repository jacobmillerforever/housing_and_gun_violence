"""Build the replication parcel directory and the atlas review queue from the same plots."""
import argparse
import csv
import gzip
import json
import re
from collections import defaultdict
from html import escape
from itertools import groupby
from pathlib import Path
from urllib.parse import urlencode


PAPER = Path(__file__).resolve().parent
PACKET = PAPER / "replication"
DATA = PACKET / "data"
ATLAS = PAPER.parent / "sites/chicago-land/dist"
LOCATIONS = DATA / "switcher_locations.csv"
DOCUMENT = PACKET / "Switcher plots.html"
ASSET = ATLAS / "assets/switchers.json"
SITE = "https://afterinfill.com"
YEARS = range(2010, 2026)


def csv_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        yield from csv.DictReader(source)


def conversions():
    episodes = {}
    for row in csv_rows(DATA / "plot_histories.csv"):
        history = "".join(row[str(year)] for year in YEARS)
        transitions = [(2011 + m.start(), 2009 + m.end()) for m in re.finditer("VC*R", history)]
        if transitions:
            episodes[row["plot_id"]] = transitions
    return episodes


def refresh_locations(episodes):
    """Extract only property street addresses and parcel IDs used by the atlas inspector."""
    import duckdb

    members = {}
    for path in sorted((ATLAS / "citywide/plots").glob("*.json.gz")):
        with gzip.open(path, "rt", encoding="utf-8") as source:
            for group, pack in json.load(source).items():
                for row in pack["rows"]:
                    pid = row[0]
                    if pid not in episodes:
                        continue
                    if pid in members or not row[16] or row[17] != group or row[6] != episodes[pid][0][0]:
                        raise ValueError(f"Mismatched switcher in atlas plot release: {pid}")
                    members[pid] = sorted(row[15])
    if members.keys() != episodes.keys():
        raise ValueError("The full citywide atlas release is needed to refresh parcel identifiers.")
    catalog = PAPER.parent / "data/interim/research/plot_year_review_v1/catalog.duckdb"
    with duckdb.connect(str(catalog), read_only=True) as db:
        db.execute("create temp table switcher_members (plot_id varchar, pin10 varchar)")
        db.executemany("insert into switcher_members values (?, ?)",
                       [(pid, pin) for pid, pins in members.items() for pin in pins])
        # The inspector chooses the latest recorded property address. For a tie it
        # uses the lowest member PIN then the alphabetically first street address.
        addresses = db.execute("""
            select m.plot_id, a.prop_address_full, try_cast(a.year as integer) address_year
            from switcher_members m join addresses a using(pin10)
            where nullif(trim(a.prop_address_full), '') is not null and address_year between 2010 and 2025
            qualify row_number() over (partition by m.plot_id order by address_year desc, m.pin10, a.prop_address_full) = 1
        """).fetchall()
    recorded = {pid: (address.strip(), year) for pid, address, year in addresses}
    if recorded.keys() != members.keys():
        raise ValueError("A switcher lacks a verified property address in the release.")
    with LOCATIONS.open("w", encoding="utf-8", newline="") as target:
        writer = csv.writer(target, lineterminator="\n")
        writer.writerow(("plot_id", "parcel_numbers", "property_address", "address_year"))
        for pid in sorted(members):
            writer.writerow((pid, "|".join(members[pid]), *recorded[pid]))


def review_roster(episodes):
    geography = {r["plot_id"]: (r["block_group"], r["community_area"])
                 for r in csv_rows(DATA / "plot_geography.csv") if r["plot_id"] in episodes}
    names = {r["community_area"]: r["community_name"] for r in csv_rows(DATA / "community_areas.csv")}
    cohort = {}
    for pid, transitions in episodes.items():
        group, _ = geography[pid]
        onset = transitions[0][0]
        cohort[group] = min(cohort.get(group, onset), onset)
    named = {r["plot_id"]: r for r in csv_rows(LOCATIONS)}
    if named.keys() != episodes.keys():
        raise ValueError("The published location supplement must cover every switching plot.")
    first_year_pins = defaultdict(set)
    for row in csv_rows(DATA / "first_year_construction_parcels.csv"):
        first_year_pins[row["plot_id"], row["group"], int(row["cohort"])].add(row["pin10"])
    roster = []
    derived_first_year_pins = {}
    for pid, transitions in episodes.items():
        group, community = geography[pid]
        onset, housing = transitions[0]
        first = onset == cohort[group] and cohort[group] >= 2012
        place = named[pid]
        pins = place["parcel_numbers"].split("|")
        if not all(re.fullmatch(r"\d{10}", pin) for pin in pins) or not place["property_address"].strip():
            raise ValueError(f"Invalid parcel identifiers or address for {pid}")
        if first:
            derived_first_year_pins[pid, group, cohort[group]] = set(pins)
        plot = dict(id=pid, group=group, cohort=cohort[group], onset=onset, housing=housing,
                    first=first, baseline=cohort[group] == 2011, address=place["property_address"],
                    neighborhood=names[community], pins=pins)
        if len(transitions) > 1:
            plot["additionalEpisodes"] = [{"onset": start, "housing": end} for start, end in transitions[1:]]
        roster.append(plot)
    if derived_first_year_pins != first_year_pins:
        raise ValueError("Treatment-defining parcels differ from the paper's first-year roster.")
    return sorted(roster, key=lambda p: (p["baseline"], p["cohort"], not p["first"], p["group"],
                                         p["onset"], p["address"], p["id"]))


def plot_row(plot):
    params = dict(group=plot["group"], plot=plot["id"], year=plot["onset"], review="switchers", scope="all")
    url = escape(SITE + "/atlas.html?" + urlencode(params), quote=True)
    address = escape(plot["address"])
    status = "Baseline group" if plot["baseline"] else "First-year plot" if plot["first"] else "Later plot"
    dates = [(plot["onset"], plot["housing"])]
    dates.extend((ep["onset"], ep["housing"]) for ep in plot.get("additionalEpisodes", []))
    return ("<tr><td><a class=\"parcel\" href=\"" + url + "\">" + address + "</a></td>"
            "<td>" + "<br>".join(plot["pins"]) + "</td><td>" + escape(plot["neighborhood"]) +
            "</td><td>" + plot["group"] + "</td><td>" + "<br>".join(str(start) for start, _ in dates) +
            "</td><td>" + "<br>".join(str(end) for _, end in dates) + "</td><td>" + status + "</td></tr>")


def document(plots):
    sections = []
    jumps = []
    for cohort, cohort_plots in groupby(plots, key=lambda p: p["cohort"]):
        rows = list(cohort_plots)
        title = str(cohort) + (" baseline groups" if cohort == 2011 else " cohort")
        groups = len({p["group"] for p in rows})
        jumps.append(f'<a href="#year-{cohort}">{title if cohort == 2011 else cohort}</a>')
        sections.append(f'<section id="year-{cohort}"><h2>{title}</h2>'
                        f'<p>{len(rows):,} plots in {groups:,} block groups</p>'
                        '<div class="scroller"><table><thead><tr>' +
                        ''.join(f'<th scope="col">{name}</th>' for name in
                                ("Street address · parcel history", "Parcel PIN", "Neighborhood", "Block group",
                                 "Construction", "Housing", "Study timing")) +
                        '</tr></thead><tbody>\n' + '\n'.join(plot_row(p) for p in rows) +
                        '\n</tbody></table></div><a class="top" href="#cohorts">Back to cohorts</a></section>')
    initial = [p for p in plots if p["first"]]
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Vacant-to-housing switches by cohort · After Infill</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;color:#29453b;background:#F6F5F2;font:16px/1.55 Georgia,serif}}
.directory-brand{{display:block;padding:12px clamp(16px,4vw,48px);border-bottom:3px double #29453b;font:32px/1.1 Georgia,serif;letter-spacing:-.065em;text-decoration:none}}
main{{max-width:1220px;margin:auto;padding:24px clamp(16px,4vw,48px) 64px}}h1,h2{{line-height:1.2;font-weight:400}}
h1{{font-size:clamp(26px,4vw,38px)}}h2{{font-size:23px;margin:0}}p{{max-width:83ch;margin:10px 0}}
nav{{display:flex;flex-wrap:wrap;gap:4px 14px;margin:8px 0}}a{{color:#365e48;text-underline-offset:.15em}}
a:focus-visible{{outline:2px solid currentColor;outline-offset:2px}}section{{border-top:1px solid #afb8bf;padding-top:16px;margin:32px 0}}.scroller{{overflow:auto}}
table{{border-collapse:collapse;width:100%;font:14px/1.4 "Segoe UI",Arial,sans-serif;font-variant-numeric:tabular-nums}}
td,th{{text-align:left;border-bottom:1px solid #acb39e;padding:7px 8px;vertical-align:top}}th{{background:#f5f5f1}}
th:first-child,td:first-child{{min-width:15em}}.top{{display:inline-block;margin-top:12px;font-size:14px}}
@media print{{nav,.top{{display:none}}.scroller{{overflow:visible}}th:first-child,td:first-child{{min-width:0}}th,td{{font-size:9px}}tr{{break-inside:avoid}}}}
</style></head><body><header class="directory-mast"><a class="directory-brand" href="{SITE}/">After Infill</a></header><main>
<h1>Vacant-to-housing switches by cohort</h1>
<p>Each address opens the parcel history at the first year construction is visible, or the first year of housing for a direct switch. Use <strong>Next parcel</strong> in the atlas to continue in directory order.</p>
<p>These {len(plots):,} distinct plots changed from vacant land to housing during 2010–2025. The block group’s first construction year determines its cohort. The {len(initial):,} first-year plots set treatment timing in the paper’s {len({p['group'] for p in initial}):,} switching block groups. Later plots appear in the same cohort. Groups that already switched in 2011 appear at the end because the paper excludes them from estimation.</p>
<p>PINs are ten-digit Cook County parcel numbers. A plot can contain several PINs. The street address is the latest recorded property address through 2025. Neighborhoods follow Chicago’s official community areas. When a plot switched twice, the row lists both sets of years.</p>
<h2 id="cohorts">Cohorts</h2><nav aria-label="Jump to a cohort">{" ".join(jumps)}</nav>
{"".join(sections)}
</main></body></html>
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh-locations", action="store_true",
                        help="Regenerate the address/PIN supplement from the local citywide atlas and assessor catalog.")
    args = parser.parse_args()
    episodes = conversions()
    if args.refresh_locations:
        refresh_locations(episodes)
    plots = review_roster(episodes)
    DOCUMENT.write_bytes(document(plots).encode("utf-8"))
    ASSET.write_bytes((json.dumps({"version": 1, "plots": plots}, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
    print(f"{len(plots):,} distinct plots; {sum(p['first'] for p in plots):,} first-year treatment plots.")


if __name__ == "__main__":
    main()
