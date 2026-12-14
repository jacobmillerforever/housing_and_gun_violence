"""Prepare a new model vintage or recompute the paper's citywide headline."""

import argparse
from collections import Counter
import csv
import json
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

if __package__:
    from .reproduce import PACKET, digest, paper_roster, require_paper_roster
else:
    from reproduce import PACKET, digest, paper_roster, require_paper_roster


BASE_YEAR = 2010
STATES = frozenset("RVCNBAYO")


def decoded_release(model_dir):
    """Use the complete verified panel, including any plots outside the paper."""
    import pandas as pd

    receipt = json.loads((model_dir / "SCORES_VERIFIED.json").read_bytes())
    first, last = receipt["first_year"], receipt["last_year"]
    if first != BASE_YEAR or last < first or receipt["years"] != last - first + 1:
        raise ValueError("Score receipt has inconsistent year coverage.")
    source = model_dir / f"parcel_histories_{first}_{last}.parquet"
    if digest(source) != receipt["histories_sha256"]:
        raise ValueError("History file differs from the score verification receipt.")
    histories = pd.read_parquet(source, columns=["plot_id", "replacement_history"])
    return histories, first, last, receipt["plots"], dict(model_sha256=receipt["model_sha256"],
                                                         source_sha256=receipt["histories_sha256"])


def current_v13():
    """Use the same generation of annual scores and inputs accepted by Studio."""
    import sys
    import duckdb

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "scripts"))
    from v13_data import current_release, current_scores

    release = current_release(root)
    source = current_scores(root, release)
    if source is None:
        raise ValueError("No verified scores for the current V13 release.")
    receipt = json.loads((release / "scores.json").read_bytes())
    manifest = json.loads((release / "manifest.json").read_bytes())
    with duckdb.connect(config={"threads": 2, "memory_limit": "900MB"}) as db:
        histories = db.execute("""
            SELECT plot_id, string_agg(predicted_state, '' ORDER BY year) AS replacement_history
            FROM read_parquet(?) GROUP BY plot_id
        """, [str(source)]).df()
    if digest(source) != receipt["sha256"] or digest(release / "manifest.json") != receipt["manifest_sha256"]:
        raise ValueError("The V13 score release changed during conversion.")
    years = manifest["years"]
    return histories, years[0], years[-1], manifest["population"]["plots"], dict(
        model_sha256=receipt.get("model_sha256"), source_sha256=receipt["sha256"],
        manifest_sha256=receipt["manifest_sha256"])


def convert_histories(model_dir, output):
    """Expand decoded sequences only for members of the frozen CMAP 2010 roster."""
    if output.resolve().is_relative_to(PACKET.resolve()):
        raise ValueError("Write the new vintage outside the published replication folder.")
    roster = paper_roster()
    histories, first, last, source_plots, metadata = (
        current_v13() if model_dir is None else decoded_release(model_dir)
    )
    if (len(histories) != source_plots or histories.plot_id.isna().any()
            or histories.plot_id.eq("").any() or histories.plot_id.duplicated().any()):
        raise ValueError("Plot identifiers must be complete, unique, and match the receipt count.")
    pattern = f"[{''.join(sorted(STATES))}]{{{last - first + 1}}}"
    if not histories.replacement_history.str.fullmatch(pattern, na=False).all():
        raise ValueError("Invalid state code or year count in a model history.")
    histories = histories.loc[histories.plot_id.isin(roster)]
    require_paper_roster(set(histories.plot_id), roster, "Selected model histories")
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                            dir=output.parent, delete=False) as temp:
        staging = Path(temp.name)
    try:
        with staging.open("w", encoding="utf-8", newline="") as target:
            writer = csv.writer(target, lineterminator="\n")
            writer.writerow(["plot_id", *range(first, last + 1)])
            for plot, history in histories.sort_values("plot_id").itertuples(index=False, name=None):
                writer.writerow([plot, *history])
        staging.replace(output)
    finally:
        staging.unlink(missing_ok=True)
    return {"file": str(output), "sha256": digest(output), "plots": len(histories),
            "source_plots": source_plots, "filtered_out_plots": source_plots - len(histories),
            "first_year": first, "last_year": last, **metadata}


def estimate(data, through, histories=None):
    """Report the authors' built-in average for the binary first-construction treatment."""
    import pandas as pd

    if through < BASE_YEAR + 2:
        raise ValueError("At least one follow-up year after the 2011 baseline is required.")
    years = list(range(BASE_YEAR, through + 1))
    files = {name: data / (name + ".csv") for name in
             ("plot_histories", "plot_geography", "block_groups", "shooting_victims")}
    if histories:
        files["plot_histories"] = histories
    groups = pd.read_csv(files["block_groups"], usecols=["group"], dtype=str).group
    geometry = pd.read_csv(files["plot_geography"], usecols=["plot_id", "block_group"], dtype=str)
    if (groups.isna().any() or groups.duplicated().any() or geometry.plot_id.isna().any()
            or geometry.plot_id.duplicated().any()):
        raise ValueError("Missing or duplicate geography identifiers.")
    roster = paper_roster()
    require_paper_roster(set(geometry.plot_id), roster, files["plot_geography"])
    group_set = set(groups)
    if not set(geometry.block_group.dropna()) <= group_set:
        raise ValueError("Plot geography contains unknown block group IDs.")
    plot_group = geometry.set_index("plot_id").block_group
    # VC*R requires eventual housing, so a new image can confirm an earlier onset.
    # Recompute first construction from the entire history for this vintage.
    conversions = Counter()
    plots_seen = set()
    columns = [str(year) for year in years]
    for chunk in pd.read_csv(files["plot_histories"], dtype=str, chunksize=25000):
        if list(chunk.columns) != ["plot_id", *columns]:
            raise ValueError(f"Expected contiguous plot histories from {BASE_YEAR} through {through}.")
        for plot_id, *states in chunk.itertuples(index=False, name=None):
            if plot_id not in roster:
                raise ValueError(f"History outside the CMAP 2010 paper roster: {plot_id}")
            if plot_id in plots_seen:
                raise ValueError(f"Duplicate history for {plot_id}")
            plots_seen.add(plot_id)
            if any(state not in STATES for state in states):
                raise ValueError(f"Invalid or missing site state for {plot_id}")
            for transition in re.finditer("VC*R", "".join(states)):
                group = plot_group.at[plot_id]
                if pd.notna(group):
                    conversions[group, BASE_YEAR + transition.start() + 1] += 1
    require_paper_roster(plots_seen, roster, files["plot_histories"])
    victim_fields = ["victim_id", "case_number", "source_row", "event_time", "valid_coordinate", "block_group"]
    victims = pd.read_csv(files["shooting_victims"], usecols=victim_fields,
                         dtype={"block_group": str, "case_number": str, "valid_coordinate": "boolean"},
                         parse_dates=["event_time"])
    if victims[victim_fields[:-1]].isna().any().any() or victims.victim_id.duplicated().any():
        raise ValueError("Incomplete or duplicate victim records.")
    if not set(victims.block_group.dropna()) <= group_set:
        raise ValueError("Victim geography contains unknown block group IDs.")
    months = set(victims.event_time.dt.to_period("M"))
    expected = set(pd.period_range(f"{BASE_YEAR}-01", f"{through}-12", freq="M"))
    if not expected <= months:
        raise ValueError("Victim extract does not cover every study month. Supply the complete vintage.")
    # Restrict before choosing each case's earliest valid coordinates.
    victims = victims.loc[victims.event_time.dt.year.between(BASE_YEAR, through)]
    ordered = victims.sort_values(["event_time", "source_row"])
    first_event = ordered.groupby("case_number").event_time.min().dt.year.rename("year")
    locations = ordered.loc[ordered.valid_coordinate].drop_duplicates("case_number").set_index("case_number")
    cases = locations[["block_group"]].join(first_event)
    index = pd.MultiIndex.from_product([groups, years[1:]], names=["group", "year"])
    panel = pd.DataFrame(index=index)
    panel["shootings"] = cases.groupby(["block_group", "year"]).size().reindex(index, fill_value=0)
    panel["conversions"] = [conversions[key] for key in index]
    panel = panel.reset_index()
    first = panel.loc[panel.conversions.gt(0)].groupby("group").year.min()
    panel = panel.loc[~panel.group.isin(first.index[first.eq(BASE_YEAR + 1)])]
    dates = first.loc[first.gt(BASE_YEAR + 1)]
    if dates.empty or len(dates) == panel.group.nunique():
        raise ValueError("Full-window inference needs switching groups and controls through the last year.")
    if __package__:
        from .replication.citywide import fit_citywide, average_total_effect
    else:
        from replication.citywide import fit_citywide, average_total_effect
    result = average_total_effect(fit_citywide(panel, effects=int(through - dates.min() + 1)))
    if result["treated_group_years"] != int((through - dates + 1).sum()):
        raise ValueError("The package fit does not cover every observed treated group-year.")
    return dict(first_year=BASE_YEAR, last_year=through, plots=len(plots_seen),
                eligible_groups=panel.group.nunique(), switching_groups=len(dates), **result,
                input_sha256={path.name: digest(path) for path in files.values()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    histories = commands.add_parser("histories", help="convert verified plot histories to the paper CSV")
    source = histories.add_mutually_exclusive_group(required=True)
    source.add_argument("--model-dir", type=Path, help="decoded histories with SCORES_VERIFIED.json")
    source.add_argument("--current-v13", action="store_true", help="use the current checked V13 annual score panel")
    histories.add_argument("--output", required=True, type=Path)
    headline = commands.add_parser("estimate", help="estimate the citywide full-window effect for one release")
    headline.add_argument("--data-dir", required=True, type=Path)
    headline.add_argument("--histories", type=Path, help="override the data directory's plot histories CSV")
    headline.add_argument("--through", required=True, type=int, help="last complete outcome and imagery year")
    args = parser.parse_args()
    try:
        result = (convert_histories(args.model_dir, args.output) if args.command == "histories"
                  else estimate(args.data_dir, args.through, args.histories))
        print(json.dumps(result, indent=2))
    except (OSError, KeyError, ValueError, ImportError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
