"""Reproduce the paper's subgroup comparisons and Appendix B estimates.

All event-study effects and intervals for the quartiles, halves, alerts and
calls come from did_multiplegt_dyn via main.py. Spatial exposure follows the
paper's separate Butts imputation and community-area jackknife.
"""
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.sparse import csr_matrix, hstack
from scipy.sparse.linalg import splu
from scipy.stats import t
from threadpoolctl import threadpool_limits

DATA = Path(__file__).resolve().parent / "data"


def read(name):
    return pd.read_csv(DATA / f"{name}.csv.gz", dtype={"group": str}, float_precision="round_trip")


def baseline():
    """Rank eligible block groups, keeping ties and missing denominators intact."""
    base = read("robustness").set_index("group", verify_integrity=True)
    base["high_burden"] = base.homicide_victims >= 2
    # Condominiums contribute each unit's assessment but only one footprint.
    base["acres"] = (base.home_sqft + base.vacant_sqft) / 43_560
    base["value_per_acre"] = (base.home_value + base.vacant_value) / base.acres
    base["assessed_quartile"] = pd.qcut(base.value_per_acre, 4, labels=[1, 2, 3, 4]).astype("Int64")
    base["vacancy_share"] = base.vacant / base.plots
    cuts = base.vacancy_share.quantile([.25, .50, .75]).tolist()
    base["vacancy_quartile"] = (1 + pd.cut(base.vacancy_share, [-np.inf, *cuts, np.inf],
                                          labels=False)).astype("Int64")
    if (len(base), base.high_burden.sum(), base.assessed_quartile.count(),
            base.vacancy_quartile.count()) != (2105, 997, 2079, 2096):
        raise ValueError("Check baseline coverage.")
    return base


def annual(fit):
    """Keep the authors' analytical intervals and event-time convention."""
    from main import event_table
    columns = {"Estimate": "estimate", "SE": "se", "LB CI": "lower95", "UB CI": "upper95",
               "Switchers": "switchers"}
    frame = event_table(fit)[list(columns)].rename(columns=columns)
    if not np.isfinite(frame.to_numpy()).all():
        raise ValueError("Unsupported event year.")
    return frame.rename_axis("event_year")


def quartiles(panel, base):
    """Four separate comparisons, a pooled within-rank fit, and a common-control fit."""
    from main import fit_citywide, average_total_effect
    summaries, paths = {}, {}
    for measure in ("vacancy", "assessed"):
        rank = base[measure + "_quartile"].dropna().astype(int).rename("quartile")
        ranked = panel.join(rank, on="group", how="inner", validate="many_to_one")
        samples = {f"Q{q}": rows for q, rows in ranked.groupby("quartile")}
        samples.update(Pooled=ranked, Unrestricted=ranked)
        for name, rows in samples.items():
            # Vacancy Q1 has no first conversions before 2014.
            effects = 2026 - int(rows.cohort.min())
            fit = fit_citywide(rows, effects=effects, placebo=7,
                               trends_nonparam=["quartile"] if name == "Pooled" else None)
            events = annual(fit)
            avg = average_total_effect(fit)
            if avg["treated_group_years"] != events.loc[0:, "switchers"].sum():
                raise ValueError("Event years lost treated groups.")
            summaries[measure, name] = {
                "groups": rows.group.nunique(), "switchers": int(events.at[0, "switchers"]), **avg,
                "joint_pre_p": fit["did_multiplegt_dyn"]["p_jointplacebo"],
            }
            paths[measure, name] = events
    summary = pd.DataFrame.from_dict(summaries, orient="index")
    summary.index = pd.MultiIndex.from_tuples(summary.index, names=["measure", "sample"])
    return summary, pd.concat(paths, names=["measure", "sample", "event_year"])


def halves(panel, first_half, labels):
    """Put common cohort weights on each half, preserving unit weight for controls."""
    from main import fit_citywide, cohort_sample
    ranked = panel.join(first_half.dropna().rename("first_half"), on="group", how="inner")
    ranked["half"] = np.where(ranked.pop("first_half"), labels[0], labels[1])
    series = {}
    for first, last, placebo in [(2012, 2019, 0), (2014, 2019, 2), (2020, 2024, 2)]:
        rows = cohort_sample(ranked.loc[ranked.year <= last + 1], first, last)
        starts = rows.loc[rows.year.eq(rows.cohort)]
        counts = pd.crosstab(starts.cohort, starts.half).reindex(columns=labels[:2], fill_value=0)
        if counts.empty or (counts == 0).any().any():
            raise ValueError("Each construction cohort must contribute groups to both halves.")
        weights = counts.rdiv(counts.sum(axis=1), axis=0).stack()
        treated = rows.year.ge(rows.cohort)
        rows["cohort_weight"] = 1.0
        keys = pd.MultiIndex.from_frame(rows.loc[treated, ["cohort", "half"]])
        rows.loc[treated, "cohort_weight"] = weights.reindex(keys).to_numpy()
        options = dict(effects=2, placebo=placebo, weight="cohort_weight")
        by_half = {label: annual(fit_citywide(rows.loc[rows.half.eq(label)], **options))
                   for label in labels[:2]}
        if first == 2012:
            by_half = {name: frame.loc[[1]] for name, frame in by_half.items()}
        if first == 2020:
            # Signed outcomes identify the recent year-one contrast and its
            # analytical covariance in one fit with within-category controls.
            rows["signed_shootings"] = rows.shootings * np.where(rows.half.eq(labels[0]), 2, -2)
            contrast = annual(fit_citywide(rows, outcome="signed_shootings",
                                          trends_nonparam=["half"], **options))
            np.testing.assert_allclose(contrast.estimate, by_half[labels[0]].estimate -
                                       by_half[labels[1]].estimate, atol=1e-12)
            by_half[labels[2]] = contrast.loc[[1]]
        series[f"{first}-{last}"] = pd.concat(by_half, names=["half", "event_year"])
    return pd.concat(series, names=["period"])[["estimate", "se", "lower95", "upper95"]]


def outcome_support(panel, events):
    """Count distinct controls at each horizon using observed endpoint pairs."""
    cohorts = panel.groupby("group").cohort.first()
    covered = panel.groupby("group").year.min()
    last = int(panel.year.max())
    result = []
    for h, row in events.iterrows():
        forward = h if h >= 0 else -2 - h
        eligible = set()
        switchers = 0
        for year in range(int(panel.year.min()) + 1, last - forward + 1):
            observed = covered <= min(year + h, year - 1)
            count = int((observed & cohorts.eq(year)).sum())
            if count:
                switchers += count
                eligible.update(cohorts.index[observed & cohorts.gt(year + forward)])
        if switchers != row.switchers:
            raise ValueError("Check the comparison window.")
        result.append(len(eligible))
    return result


def outcomes(panel):
    """Use only group-years with coverage and an untreated baseline."""
    from main import fit_citywide, average_total_effect
    summaries, paths = {}, {}
    cohort = panel.groupby("group").cohort.first()
    for name, outcome in (("ShotSpotter", "shotspotter"), ("Proactive calls", "proactive"),
                          ("Proactive calls excluding outlier", "proactive")):
        rows = read(outcome)
        if name.endswith("outlier"):
            rows = rows[rows.group.ne("170318431001")].copy()
        rows["cohort"] = rows.group.map(cohort)
        if rows.cohort.isna().any() or (rows.groupby("group").year.min() >=
                                        rows.groupby("group").cohort.first()).any():
            raise ValueError("Missing untreated baseline.")
        rows["conversions"] = rows.year.eq(rows.cohort).astype(int)
        effects = int(rows.year.max() - rows.year.min())
        fit = fit_citywide(rows, effects=effects, placebo=effects // 2, outcome=outcome)
        events = annual(fit)
        events["controls"] = outcome_support(rows, events)
        summaries[name] = dict(groups=rows.group.nunique(), switchers=int(events.at[0,"switchers"]),
                               **average_total_effect(fit))
        paths[name] = events
    return (pd.DataFrame.from_dict(summaries, orient="index").rename_axis("sample"),
            pd.concat(paths, names=["sample", "event_year"]))


# Spatial estimator from the study's original replication code.
def spatial_study(frame):
    year = frame.year.to_numpy()
    own, neighbor = frame.own.to_numpy(), frame.neighbor.to_numpy()
    onset = np.minimum(own,neighbor)
    clean = year < onset
    outcome = frame.shootings.to_numpy()
    # Dummy variables for each group and each year following the 2011 baseline.
    groups = pd.factorize(frame.group)[0]
    group_fe = csr_matrix((np.ones(len(frame)), (np.arange(len(frame)),groups)))
    year_fe = csr_matrix(year[:,None] == np.arange(2012,2026))
    design = hstack([group_fe, year_fe], format="csr")
    untreated = design[clean]
    solve = splu((untreated.T @ untreated).tocsc()).solve
    residual = outcome - design @ solve(untreated.T @ outcome[clean])

    # Estimate the two sets of pre-exposure coefficients jointly after removing both fixed effects.
    lead_flags = np.column_stack([(kind & (year-onset == h))[clean] for kind in (own<=neighbor, neighbor<own)
                                 for h in range(-5,0)]).astype(float)
    leads = lead_flags - untreated @ solve(untreated.T @ lead_flags)
    pre = np.linalg.solve(leads.T @ leads, leads.T @ residual[clean])
    rows = []
    for label, first, active, pre_values in [
        ("Own", own, year>=own, pre[:5]), ("Next door", neighbor, (year>=neighbor)&(year<own), pre[5:])]:
        for h, value in zip(range(-5,0), pre_values):
            rows.append((label,h,value,np.nan,np.nan))
        for h in [*range(14),"All post years"]:
            keep = active if h == "All post years" else active & (year-first == h)
            rows.append((label,h,residual[keep].mean(),len(np.unique(groups[keep])),keep.sum()))
    return pd.DataFrame(rows, columns=["exposure","event_year","estimate","groups","group_years"]).set_index(["exposure","event_year"])


def spillovers(full, panel, base):
    """Evaluate own and adjacent exposure using all groups to date neighboring starts."""
    edges = pd.read_csv(DATA / "neighbors.csv.gz", dtype=str)
    neighbors = pd.concat([edges, edges.rename(columns={"group_a":"group_b","group_b":"group_a"})])
    own = full.groupby("group").cohort.first()
    neighbors["neighbor_year"] = neighbors.group_b.map(own)
    first = neighbors.groupby("group_a").neighbor_year.min()
    frame = panel.assign(own=panel.group.map(own), neighbor=panel.group.map(first).fillna(9999),
                         area=panel.group.map(base.community_area))
    frame = frame[frame.neighbor > 2011]
    areas = frame.area.unique()
    if len(areas) != 77 or frame.group.nunique() != 1851:
        raise ValueError("Check unexposed baseline and community areas.")
    with threadpool_limits(limits=1):
        result = spatial_study(frame)
        leave_out = np.array([spatial_study(frame[frame.area != area]).estimate.to_numpy()
                              for area in areas])
    result["se"] = np.sqrt((len(areas)-1)*leave_out.var(axis=0))
    critical = t.ppf(.975, len(areas)-1)
    result["lower95"] = result.estimate - critical * result.se
    result["upper95"] = result.estimate + critical * result.se
    return result


def coverage():
    """Recreate Appendix B assessment coverage and the historical homicide split."""
    base = baseline()
    shots = read("panel").query("year == 2010").set_index("group").shootings
    values = base.value_per_acre.quantile([.25,.5,.75])
    table = pd.Series({
        "Eligible home records":base.all_homes.sum(),
        "Matched homes":base.matched_homes.sum(),
        "Vacant lots":base.vacant_sites.sum(),
        "Groups without study plots":base.vacancy_share.isna().sum(),
        "Groups with no vacant plots":base.vacancy_share.eq(0).sum(),
        "Groups without matched homes":base.value_per_acre.isna().sum(),
        "Assessed value per acre, 25th percentile":values.loc[.25],
        "Assessed value per acre, median":values.loc[.5],
        "Assessed value per acre, 75th percentile":values.loc[.75],
        "Vacancy share, 75th percentile (%)":100*base.vacancy_share.quantile(.75),
        "Higher homicide burden, groups":int(base.high_burden.sum()),
        "Higher homicide burden, share of 2010 shootings (%)":
            100*shots.loc[base.index[base.high_burden]].sum()/shots.loc[base.index].sum(),
    }, name="value")
    np.testing.assert_array_equal(table.iloc[:6], [556383, 552185, 30616, 9, 863, 26])
    return table.to_frame()


def run():
    """Return all estimates as labeled DataFrames without writing to disk."""
    from main import load_panel, study_panel
    full, base = load_panel(), baseline()
    panel = study_panel(full)
    summary, events = quartiles(panel, base)
    alert_summary, alert_paths = outcomes(full)
    return {
        "quartiles": summary,
        "quartile_events": events,
        "homicide": halves(panel, base.high_burden,
                           ("Higher burden", "Lower burden", "Higher minus lower")),
        "spillovers": spillovers(full, panel, base),
        "outcomes": alert_summary,
        "outcome_events": alert_paths,
    }


if __name__ == "__main__":
    for title, table in run().items():
        print("\n" + title.replace("_", " ").title())
        print(table.round(5).to_string())
