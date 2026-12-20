"""Rebuild the study population and descriptive exhibits from grouped counts.

Run python descriptive.py, or import this module and call run() for the tables.
The 2010 study cohort and the broader 2025 ownership inventory stay separate.
"""
from collections import Counter
import json
from pathlib import Path
import re

import numpy as np
import pandas as pd


DATA = Path(__file__).resolve().parent / "data"
YEARS = list(range(2010, 2026))
NEVER = 9999
WILCOX = "170312607001"
STATES = {
    "R": "Residential structure", "V": "Unused vacant land",
    "C": "Construction or demolition", "Y": "Side yard",
    "A": "Accessory structure only", "O": "Other active open land",
    "N": "Nonresidential building", "B": "Building of unknown use", "X": "Outside scope",
}


def read(name):
    return pd.read_csv(DATA / name, dtype={"group": str})


def check(condition, message):
    if not condition:
        raise ValueError(message)


def histories():
    """Each row counts plots with the same 16 annual states in one census group."""
    rows = read("histories.csv.gz")
    check(rows.history.str.fullmatch("[" + "".join(STATES) + "]{16}").all()
          and rows.plots.gt(0).all() and rows.plots.sum() == 488506
          and not rows.duplicated(["group", "history"]).any(), "Invalid study histories.")
    return rows


def gains(history):
    """Yield the first construction year and year housing appears for each qualifying event."""
    for match in re.finditer("VC*R", history):
        before = history[:match.start() + 1]
        if before.startswith("V") or before.endswith("VVV"):
            yield YEARS[match.start() + 1], YEARS[match.end() - 1]


def losses(history):
    """Apply the reverse screen from the first vacant year, excluding construction."""
    for match in re.finditer("RC*V", history):
        after = history[match.end() - 1:]
        if after.startswith("VVV"):
            screen = "three_years"
        elif after.endswith("V"):
            screen = "vacant_2025_only"
        else:
            screen = "excluded"
        yield YEARS[match.start() + 1], screen


def annual(rows=None):
    """Stock counts include ten plots without an assigned block group."""
    rows = histories() if rows is None else rows
    totals = rows.groupby("history").plots.sum()
    frame = pd.DataFrame({year: totals.groupby(totals.index.str[i]).sum()
                          for i, year in enumerate(YEARS)}).T
    frame = frame.reindex(columns=STATES, fill_value=0).fillna(0).astype(int)
    check(frame.sum(axis=1).eq(488506).all() and frame.X.eq(1).all(), "Land-use totals changed.")
    frame["Other buildings"] = frame.N + frame.B
    return frame.drop(columns=["N","B","X"]).rename(columns=STATES).rename_axis("Year")


def transitions(rows=None):
    """Annual flows. Both directions use onset dates, including the first C when present."""
    rows = histories() if rows is None else rows
    audit = pd.DataFrame(0, index=YEARS[1:], columns=[
        "direct", "via_construction", "three_years", "vacant_2025_only", "excluded"])
    for history, plots in rows.groupby("history").plots.sum().items():
        events = list(gains(history))
        check(len(events) <= 1, "Unexpected second conversion on the same plot.")
        for start, arrival in events:
            audit.at[start, "direct" if start == arrival else "via_construction"] += plots
        for year, screen in losses(history):
            audit.at[year, screen] += plots
    audit.insert(0, "Housing to unused vacancy", audit.three_years + audit.vacant_2025_only)
    audit.insert(0, "Unused vacancy to housing", audit.direct + audit.via_construction)
    return audit.rename_axis("Year")


def treatment(rows=None):
    """Reconstruct annual vacancies, starts and absorbing treatment for all 2,167 groups."""
    rows = histories() if rows is None else rows
    groups = read("baseline.csv.gz").group
    unassigned = rows.group.eq("unassigned")
    check(groups.is_unique and len(groups) == 2167 and rows.loc[unassigned, "plots"].sum() == 10
          and rows.loc[~unassigned, "group"].isin(groups).all(), "Check study geography.")
    # Zero-plot groups remain in the analysis. Unassigned plots do not set a cohort.
    index = pd.MultiIndex.from_product([groups, YEARS], names=["group","year"])
    stock, vacancy, starts = Counter(), Counter(), Counter()
    for group, history, n in rows.loc[~unassigned].itertuples(index=False):
        stock[group] += n
        for year, state in zip(YEARS, history):
            if state == "V":
                vacancy[group, year] += n
        for year, _ in gains(history):
            starts[group, year] += n
    panel = index.to_frame(index=False)
    panel["plots"] = [stock[g] for g in panel.group]
    panel["vacant"] = [vacancy[k] for k in index]
    panel["conversions"] = [starts[k] for k in index]
    first = panel[panel.conversions.gt(0)].groupby("group").year.min()
    panel["cohort"] = panel.group.map(first).fillna(NEVER).astype(int)
    panel["treated"] = panel.year.ge(panel.cohort).astype(int)
    review = read("review_counts.csv.gz").set_index(["group", "year"]).reviewed_conversions
    check(review.index.is_unique and review.index.isin(index).all(), "Unmatched reviewed dates.")
    panel["reviewed_conversions"] = review.reindex(index, fill_value=0).to_numpy()
    check(panel.reviewed_conversions.between(0, panel.conversions).all(), "Invalid review counts.")
    onset = panel.year.eq(panel.cohort)
    panel["first_year_plots"] = panel.conversions.where(onset, 0)
    panel["reviewed_first_year_plots"] = panel.reviewed_conversions.where(onset, 0)
    # Independent comparison to starts tabulated for the estimation panel.
    observed = read("panel.csv.gz").set_index(["group","year"]).sort_index()
    pd.testing.assert_series_equal(panel.set_index(["group","year"]).conversions.sort_index(),
                                   observed.conversions, check_dtype=False)
    return panel


def switchers(panel):
    """Summarize the event-study cohorts, excluding groups treated at baseline."""
    eligible = panel[panel.cohort.between(2012, 2025)].copy()
    eligible["converted_plot_years"] = (2026 - eligible.year) * eligible.conversions
    by_group = eligible.groupby(["cohort", "group"])[
        ["first_year_plots", "reviewed_first_year_plots", "conversions", "reviewed_conversions",
         "treated", "converted_plot_years"]].sum()
    check(by_group.reviewed_first_year_plots.ge(1).all(), "An onset lacks a full manual history.")
    by_group["with_ties"] = by_group.first_year_plots.gt(1).astype(int)
    by_group["groups"] = 1
    cohorts = by_group.groupby("cohort").sum().rename(columns={"treated":"treated_group_years"})
    return cohorts[["groups","with_ties","first_year_plots","reviewed_first_year_plots","conversions",
                    "reviewed_conversions","treated_group_years","converted_plot_years"]]


def first_year_tables(panel):
    """List each group's first conversion year, including groups treated in 2011.

    All plots tied for first retain the same status. A full review covers all
    16 annual labels. Only the event-study cohorts require at least one fully
    reviewed first plot in every group.
    """
    columns = ["first_year_plots", "reviewed_first_year_plots"]
    first = panel.loc[panel.year.eq(panel.cohort), ["cohort", "group", *columns]]
    first = first.set_index(["cohort", "group"], verify_integrity=True).sort_index()
    first.insert(0, "in_event_study", first.index.get_level_values("cohort") > 2011)
    first["plots_without_full_review"] = first.first_year_plots - first.reviewed_first_year_plots
    first["with_ties"] = first.first_year_plots.gt(1)
    first["has_reviewed_first_plot"] = first.reviewed_first_year_plots.gt(0)
    first["all_first_plots_reviewed"] = first.plots_without_full_review.eq(0)
    cohorts = first.groupby(level="cohort").agg(
        in_event_study=("in_event_study", "first"), groups=("first_year_plots", "size"),
        with_ties=("with_ties", "sum"), first_year_plots=("first_year_plots", "sum"),
        reviewed_first_year_plots=("reviewed_first_year_plots", "sum"),
        plots_without_full_review=("plots_without_full_review", "sum"),
        groups_with_reviewed_first_plot=("has_reviewed_first_plot", "sum"),
        groups_with_all_first_plots_reviewed=("all_first_plots_reviewed", "sum"))
    check(first.index.get_level_values("group").is_unique and cohorts.index.tolist() == YEARS[1:]
          and first.first_year_plots.gt(0).all(), "Check first-year coverage.")
    check(cohorts.loc[2011, ["groups", "with_ties", *columns,
                           "groups_with_reviewed_first_plot", "groups_with_all_first_plots_reviewed"]]
          .tolist() == [73, 17, 155, 76, 26, 19], "Check the baseline cohort.")
    study = switchers(panel)
    shared = ["groups", "with_ties", *columns]
    pd.testing.assert_frame_equal(cohorts.loc[cohorts.in_event_study, shared], study[shared])
    return {"first_year_groups":first, "first_year_cohorts":cohorts, "switchers":study}


def baseline(panel=None):
    """Derive the three comparison sets using 2011 vacancies and the first conversion year."""
    panel = treatment() if panel is None else panel
    base = read("baseline.csv.gz").set_index("group")
    base["acres"] = base.land_m2 * 640 / 1609.344**2
    residents = base.residents.where(base.residents > 0)
    base["mean_age"] = base.age_total / residents
    for col in ("black_non_hispanic","hispanic","white_non_hispanic"):
        base[col] = 100 * base[col] / residents
    counts = read("panel.csv.gz")
    base["shootings_2010"] = counts[counts.year == 2010].set_index("group").shootings
    start = panel[panel.year == 2011].set_index("group")
    base["vacant_2011"] = start.vacant
    base["cohort"] = start.cohort
    base = base[base.cohort != 2011].copy()
    base["comparison"] = np.select([base.cohort != NEVER, base.vacant_2011.gt(0)],
                                    ["Switcher", "Never, with vacancy"], default="Never, without vacancy")
    return base.reset_index()


def pretreatment(base):
    """Give each eligible group equal weight. Omit missing values separately by statistic."""
    columns = {
        "Block groups": ("group","size"), "Land area (acres), median": ("acres","median"),
        "Vacant plots, median": ("vacant_2011","median"), "Residents": ("residents","mean"),
        "Mean age (years)": ("mean_age","mean"), "Black, non-Hispanic (%)": ("black_non_hispanic","mean"),
        "Hispanic, any race (%)": ("hispanic","mean"), "White, non-Hispanic (%)": ("white_non_hispanic","mean"),
        "Median household income ($)": ("income_2010","mean"), "Shooting incidents": ("shootings_2010","mean"),
    }
    return base.groupby("comparison").agg(**columns).loc[
        ["Switcher", "Never, with vacancy", "Never, without vacancy"]].T


def community():
    """Vacancy uses 2010-cohort plot-years. Shooting victimization uses resident-years."""
    areas = read("community.csv")
    areas["vacant_pct"] = 100 * areas.vacant_plot_years / (16 * areas.plots)
    areas["victims_per_100k"] = 100000 * areas.victims / areas.resident_years
    areas["labeled"] = (areas.vacant_pct > 20) | (areas.victims_per_100k > 300)
    return areas


def ownership():
    """2025 status in the five-inventory sample, after excluding rail sites."""
    accounts = read("ownership.csv").replace({"status":{"mixed":"unresolved","unknown":"unresolved"}})
    labels = {
        "city":"City of Chicago", "county":"Cook County and Land Bank",
        "certificate":"Forfeited tax certificate", "private":"Private, no listed certificate",
        "other_public":"Other public owners", "unresolved":"Mixed or unresolved",
    }
    table = accounts.groupby("status").sum().loc[list(labels)].rename(index=labels)
    table.loc["Total"] = table.sum()
    table["Vacant plots"] = table.plots.astype(int)
    table["Percent"] = 100 * table.plots / table.at["Total", "plots"]
    table["Vacant acres"] = table.square_feet / 43560
    table["Share of vacant acres (%)"] = 100 * table.square_feet / table.at["Total", "square_feet"]
    return table.drop(columns=["plots","square_feet"])


def validation():
    """Compute rates from frozen aggregate counts, without fitting or scoring a model."""
    saved = json.loads((DATA / "validation.json").read_text())
    codes = saved["classes"]
    matrix = pd.DataFrame(saved["matrix"], index=codes, columns=codes).rename_axis(
        index="Reviewed", columns="Predicted")
    rows = pd.DataFrame({key:saved[key] for key in ["conversions","one_way"]}).T
    rows["recall"] = rows.correct / rows.human
    rows["precision"] = rows.correct / rows.flagged
    rows["f1"] = 2 * rows.correct / (rows.human + rows.flagged)
    n = saved["plots"]
    count = matrix.to_numpy().sum()
    observed = saved["conversions"]["human"]
    rates = pd.DataFrame({
        "Annual state": (np.trace(matrix.to_numpy()), count),
        "All 16 years": (saved["exact_histories"], n),
        "Construction start exact": (saved["starts_exact"], observed),
        "Housing arrival exact": (saved["arrivals_exact"], observed),
        "Housing arrival within one year": (saved["arrivals_within_one"], observed),
    }, index=["correct","total"]).T
    rates["fraction"] = rates.correct / rates.total
    counts = {**saved["plots_by_split"], "test in study cohort": n,
              "prior image model exposure": saved["prior_exposure"],
              "manually reviewed plots": saved["manual_plots"],
              "manually reviewed plot-years": saved["manual_plot_years"]}
    return {"review":pd.DataFrame.from_dict(counts, orient="index", columns=["count"]),
            "confusion":matrix, "accuracy":rates, "classification":rows}


def context(rows, areas, stocks, owners):
    """Check the setting examples using only counts and areas at aggregate geography."""
    info = json.loads((DATA / "setting.json").read_text())
    wilcox = rows[rows.group == WILCOX]
    cases = read("panel.csv.gz")
    land = read("baseline.csv.gz").set_index("group").at[WILCOX, "land_m2"]
    incidents = cases.loc[cases.group == WILCOX, "shootings"].sum()
    check(incidents == info["wilcox_incidents"], "Wilcox assignments changed.")
    tab = pd.DataFrame.from_dict(info["wilcox_vacant_status"], orient="index", columns=["plots"])
    tab.loc["Total vacant"] = tab.sum()
    vacant = wilcox.loc[wilcox.history.str.endswith("V"), "plots"].sum()
    check(tab.at["Total vacant","plots"] == vacant, "Wilcox vacancies changed.")
    wil = {"Land area (square miles)":land / 2589988.11, "Study plots":wilcox.plots.sum(),
           "Vacant in 2010":wilcox.loc[wilcox.history.str.startswith("V"), "plots"].sum(),
           "Vacant in 2025":vacant,
           "Conversions":sum(row.plots * len(list(gains(row.history))) for row in wilcox.itertuples()),
           "Lost housing and stayed vacant":wilcox.loc[wilcox.history.str.fullmatch("R+C*V+"), "plots"].sum(),
           "Shooting incidents":incidents, "Victims":info["wilcox_victims"],
           "Chicago street blocks in top 1% all five years":info["city_streets_by_years_in_top_one_percent"]["5"]}
    universe = info["five_vintage_plots"] - info["rail_exclusions"]
    plots = owners["Vacant plots"]
    public = plots["City of Chicago"] + plots["Cook County and Land Bank"] + plots["Other public owners"]
    close = areas.loc[areas.community_area.isin([67,68]), "vacant_2025"].sum()
    check(plots["Total"] == areas.vacant_2025.sum() and areas.plots.sum() == rows.plots.sum()
          and areas.vacant_plot_years.sum() == stocks["Unused vacant land"].sum(), "Wrong citywide scope.")
    comparison = info["comparison_2023"]
    sqft = comparison["zoned_vacant_sqft"]
    other = {"2023 study vacancies":stocks.at[2023,"Unused vacant land"],
             "2023 CMAP vacancies":comparison["cmap_vacant"],
             "2023 assessor vacancies":comparison["assessor_vacant"],
             "2023 residential zoning, vacant acres":sqft / 43560,
             "Assessor misses, lower (%)":100 * (1 - comparison["possibly_covered_sqft"] / sqft),
             "Assessor misses, upper (%)":100 * comparison["not_certainly_covered_sqft"] / sqft,
             "2025 study vacancies":stocks.at[2025,"Unused vacant land"],
             "2025 five-inventory plots excluding rail":universe,
             "2025 vacant (%)":100 * plots["Total"] / universe,
             "Englewood and West Englewood share (%)":100 * close / plots["Total"],
             "Chicago Housing Authority among largest 100":info["cha_in_largest_100"],
             "Publicly owned":public,
             "Public ownership or certificate (%)":100 * (public + plots["Forfeited tax certificate"]) / plots["Total"]}
    return {"wilcox":pd.DataFrame.from_dict(wil, orient="index", columns=["value"]),
            "wilcox_ownership":tab, "vacancy":pd.DataFrame.from_dict(other, orient="index", columns=["value"]),
            "eligibility":pd.DataFrame.from_dict(info["eligibility_2010"], orient="index", columns=["plots"])}


def run():
    """Return DataFrames for the paper, with separate count checks for the switcher audit."""
    rows = histories()
    panel = treatment(rows)
    stocks = annual(rows)
    flows = transitions(rows)
    audit = first_year_tables(panel)
    groups = audit["switchers"]
    base = baseline(panel)
    areas = community()
    owners = ownership()
    unfinished = rows.loc[rows.history.str.contains("VC+$")]
    screen = unfinished.history.str.startswith("V") | unfinished.history.str.contains("VVVC+$")
    counts = {
        "Study plots":rows.plots.sum(), "Study plot-years":rows.plots.sum() * len(YEARS),
        "Vacancy to housing":flows.iloc[:,0].sum(), "Via construction":flows.via_construction.sum(),
        "Direct to housing":flows.direct.sum(), "Housing to vacancy":flows.iloc[:,1].sum(),
        "Unfinished":unfinished.plots.sum(), "Unfinished meeting vacancy screen":unfinished.loc[screen,"plots"].sum(),
        "All groups":panel.group.nunique(), "Converted in 2011":panel.loc[panel.cohort == 2011,"group"].nunique(),
        "Eligible groups":len(base), "Switchers":groups.groups.sum(),
        "Switchers at +13":groups.at[2012,"groups"], "Never treated":base.cohort.eq(NEVER).sum(),
        "First-year plots":groups.first_year_plots.sum(), "Fully reviewed first-year plots":groups.reviewed_first_year_plots.sum(),
        "Treated group-years":groups.treated_group_years.sum(), "Eligible conversions":groups.conversions.sum(),
        "Fully reviewed eligible conversions":groups.reviewed_conversions.sum(),
        "Converted plot-years":groups.converted_plot_years.sum(),
    }
    check(groups.groups.sum() == 527 and groups.first_year_plots.sum() == 778
          and groups.conversions.sum() == 1857 and groups.treated_group_years.sum() == 4356
          and groups.converted_plot_years.sum() == 13555, "Study totals changed.")
    return {"sample":pd.DataFrame.from_dict(counts, orient="index", columns=["count"]),
            "annual":stocks, "transitions":flows, **audit, "pretreatment":pretreatment(base),
            "community":areas, "ownership":owners, **context(rows, areas, stocks, owners), **validation()}


if __name__ == "__main__":
    for name, table in run().items():
        print(f"\n{name}\n{table.to_string()}")
