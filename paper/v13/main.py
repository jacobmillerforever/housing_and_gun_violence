"""Reproduce the Chicago event study with py-did-multiplegt-dyn 0.1.8.

Run python main.py or use estimate(load_panel()) in a notebook. Every
coefficient, confidence interval and standard error comes from the authors'
Python package, with analytical covariance clustered by census block group.
"""
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path

os.environ.setdefault("POLARS_MAX_THREADS", "2")
import numpy as np
import pandas as pd
import polars as pl
from did_multiplegt_dyn import DidMultiplegtDyn

DATA = Path(__file__).resolve().parent / "data"
NEVER = 9999


def load_panel():
    """Read annual counts. A conversion is a qualifying plot's first start."""
    panel = pd.read_csv(DATA / "panel.csv.gz", dtype={"group": str})
    annual = panel.pivot(index="group", columns="year", values="conversions")
    if (annual.shape != (2167, 16) or annual.columns.tolist() != list(range(2010, 2026))
            or annual.isna().any().any() or panel.shootings.isna().any()
            or panel[["shootings", "conversions"]].lt(0).any().any()):
        raise ValueError("Expected one nonnegative count per block group and year.")
    first = panel.loc[panel.conversions.gt(0)].groupby("group").year.min()
    panel["cohort"] = panel.group.map(first).fillna(NEVER).astype(int)
    return panel


def study_panel(panel):
    """2011 provides the untreated baseline. Drop groups treated that year."""
    return panel.loc[panel.year.ge(2011) & panel.cohort.ne(2011)].copy()


def cohort_sample(panel, first, last):
    """Keep the target cohorts, plus later groups only while still untreated."""
    focal = panel.cohort.between(first, last)
    comparison = (panel.cohort > last) & (panel.year < panel.cohort)
    return panel.loc[focal | comparison].copy()


def _fit(panel, treatment, effects, placebo, outcome="shootings",
         trends_nonparam=None, weight=None):
    columns = ["group", "year", outcome, treatment, *(trends_nonparam or [])]
    if weight:
        columns.append(weight)
    with redirect_stdout(StringIO()):
        fit = DidMultiplegtDyn(
            pl.from_pandas(panel[columns]), group="group", time="year",
            outcome=outcome, treatment=treatment, cluster="group",
            effects=effects, placebo=placebo, normalized=False,
            trends_nonparam=trends_nonparam, weight=weight,
        ).fit()
    return fit.result


def fit_citywide(panel, effects, placebo=0, *, trends_nonparam=None,
                 weight=None, outcome="shootings"):
    """First construction turns treatment on for the remainder of follow-up."""
    first = panel.loc[panel.conversions.gt(0)].groupby("group").year.min()
    treated = panel.year.ge(panel.group.map(first)).astype(int)
    return _fit(panel.assign(treated=treated), "treated", effects, placebo,
                outcome, trends_nonparam, weight)


def event_table(fit):
    """Package Effect_1 is year 0, Placebo_1 is year −2. Year −1 is omitted."""
    result = fit["did_multiplegt_dyn"]
    event = result["Effects"].copy()
    event.index = [int(i.split("_")[-1]) - 1 for i in event.index]
    if "Placebos" in result:
        pre = result["Placebos"].copy()
        pre.index = [-1 - int(i.split("_")[-1]) for i in pre.index]
        event = pd.concat([pre, event])
    return event.rename_axis("event_year").sort_index()


def average_total_effect(fit):
    """Extract the package's average total effect and clustered 95% interval."""
    row = fit["did_multiplegt_dyn"]["ATE"].loc["Average_Total_Effect"]
    values = [float(row[k]) for k in ("Estimate", "SE", "LB CI", "UB CI", "Switchers")]
    if not np.isfinite(values).all():
        raise ValueError("The authors' estimator could not identify the average and its interval.")
    return dict(estimate=values[0], se=values[1], lower95=values[2], upper95=values[3],
                treated_group_years=int(values[4]))


def cohort_estimates(study):
    """Estimate each cell in the cohort-by-event-year comparison separately."""
    cells = []
    for cohort in range(2012, 2026):
        effects = 2026 - cohort
        # A placebo needs both the earlier outcome and its corresponding
        # post-construction comparison with the same untreated controls.
        placebos = min(7, cohort - 2012, effects)
        sample = cohort_sample(study, cohort, cohort)
        rows = event_table(fit_citywide(sample, effects, placebos))
        cells.append(pd.DataFrame({
            "cohort": cohort, "difference": rows.Estimate,
            "switchers": rows.Switchers.astype(int),
            "controls": (rows.N - rows.Switchers).astype(int),
        }))
    cells = pd.concat(cells).reset_index()
    cells["total_gap"] = cells.switchers * cells.difference
    return cells[["cohort", "event_year", "difference", "switchers", "controls", "total_gap"]]


def composition(cells):
    """Cohort weights and contributions at each horizon, including placebos."""
    # Control sets are nested at a given horizon, so the largest set gives
    # the count of distinct controls across cohorts.
    counts = cells.groupby("event_year").agg(
        switchers=("switchers", "sum"), controls=("controls", "max"),
        total_gap=("total_gap", "sum"),
    )
    recent = cells[cells.cohort.ge(2020)].groupby("event_year")[["switchers", "total_gap"]].sum()
    recent = recent.reindex(counts.index, fill_value=0)
    counts["recent_groups"] = recent.switchers
    counts["recent_share"] = recent.switchers / counts.switchers
    counts["recent_contribution"] = recent.total_gap / counts.switchers
    return counts


def impact(study, headline, event):
    """Translate the group-year average to totals, plot starts and plot-years."""
    treated = study.year >= study.cohort
    n = int(treated.sum())
    if n != headline["treated_group_years"]:
        raise ValueError("Treated years differ from package support.")
    avoided = -n * headline["estimate"]
    observed = int(study.loc[treated, "shootings"].sum())
    # The city total includes cases without a valid study block group.
    city = pd.read_csv(DATA / "city.csv")
    actual = int(city.loc[city.year.between(2011, 2025), "shootings"].sum())
    result = dict(avoided=avoided, local_actual=observed, city=actual,
                  local_share=avoided / (observed + avoided),
                  city_share=avoided / (actual + avoided))

    # Refit for each denominator, retaining the package's own uncertainty.
    # Starts count a plot once, while the cumulative count includes it in
    # each subsequent year, including the year construction first appeared.
    exposures = study.sort_values(["group", "year"]).copy()
    exposures["plots"] = exposures.conversions
    exposures["plot_years"] = exposures.groupby("group").plots.cumsum()
    for unit in ("plots", "plot_years"):
        fit = _fit(exposures, unit, effects=14, placebo=7)
        avg = average_total_effect(fit)
        avg["dose"] = int(exposures[unit].sum())
        post = event_table(fit).loc[0:]
        np.testing.assert_allclose(post.Estimate, event.loc[0:, "estimate"], atol=1e-10)
        np.testing.assert_allclose(-avg["estimate"] * avg["dose"], avoided, atol=1e-8)
        result[unit] = avg
    return result


def estimate(panel):
    """Return the main tables and verify the cohort decomposition of the result."""
    study = study_panel(panel)
    fit = fit_citywide(study, effects=14, placebo=7)
    headline = average_total_effect(fit)
    cells = cohort_estimates(study)
    counts = composition(cells)
    event = event_table(fit)[["Estimate", "SE", "LB CI", "UB CI", "Switchers"]].rename(
        columns={"Estimate": "estimate", "LB CI": "lower", "UB CI": "upper", "Switchers": "switchers"})
    event["switchers"] = event.switchers.astype(int)
    event["controls"] = counts.controls
    np.testing.assert_array_equal(event.switchers, counts.switchers)
    np.testing.assert_allclose(event.estimate, counts.total_gap / counts.switchers, atol=1e-10)
    post = counts.loc[0:]
    np.testing.assert_allclose(headline["estimate"], post.total_gap.sum() / post.switchers.sum())
    cohorts = study.groupby("group").cohort.first()
    sample = dict(eligible=len(cohorts), n2011=int(panel.loc[panel.cohort.eq(2011), "group"].nunique()),
                  switches=int(cohorts.ne(NEVER).sum()), never=int(cohorts.eq(NEVER).sum()),
                  in_sample=int(study.conversions.sum()), plots=int(panel.conversions.sum()),
                  mean=headline["treated_group_years"] / int(cohorts.ne(NEVER).sum()))
    return dict(headline=headline, sample=sample, event=event, cohort_event=cells,
                pre_p=float(fit["did_multiplegt_dyn"]["p_jointplacebo"]),
                composition=counts, impact=impact(study, headline, event))


if __name__ == "__main__":
    output = estimate(load_panel())
    print(output["event"].round(5).to_string())
    h, s, impact_totals = output["headline"], output["sample"], output["impact"]
    print(f"\n{s['switches']} switchers, {h['treated_group_years']:,} treated group-years")
    print(f"Mean effect {h['estimate']:+.5f}, SE {h['se']:.5f}, "
          f"95% CI [{h['lower95']:.5f}, {h['upper95']:.5f}]")
    print(f"Joint placebo p-value {output['pre_p']:.4f}")
    print(f"Estimated reduction {impact_totals['avoided']:.1f} incidents "
          f"({impact_totals['local_share']:.1%} locally, {impact_totals['city_share']:.1%} citywide)")
    for unit, label in [("plots", "converted plot"), ("plot_years", "converted plot-year")]:
        row = impact_totals[unit]
        print(f"Per {label} (n = {row['dose']:,}) {row['estimate']:+.5f}, "
              f"95% CI [{row['lower95']:.5f}, {row['upper95']:.5f}]")
