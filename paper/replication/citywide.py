"""Citywide shooting inference from the authors' did_multiplegt_dyn event study."""

from contextlib import redirect_stdout
from io import StringIO
from math import isfinite

import pandas as pd
import polars as pl
from did_multiplegt_dyn import DidMultiplegtDyn


def fit_citywide(panel, effects, placebo=0, *, trends_nonparam=None, weight=None, outcome="shootings"):
    """Switch treatment on at first construction and optionally restrict controls by stratum."""
    first_year = panel.loc[panel["conversions"].gt(0)].groupby("group")["year"].min()
    treated = panel["year"].ge(panel["group"].map(first_year)).astype(int)
    with redirect_stdout(StringIO()):
        return DidMultiplegtDyn(
            pl.from_pandas(panel.assign(treated=treated)), outcome=outcome, group="group",
            time="year", treatment="treated", effects=effects, placebo=placebo, cluster="group",
            trends_nonparam=trends_nonparam, weight=weight,
        ).fit().result


def event_table(fit):
    """Label the package's first effect as year 0 and first placebo as year -2."""
    result = fit["did_multiplegt_dyn"]
    effects = result["Effects"].copy()
    effects.index = [int(label.split("_")[-1]) - 1 for label in effects.index]
    if "Placebos" in result:
        placebos = result["Placebos"].copy()
        placebos.index = [-1 - int(label.split("_")[-1]) for label in placebos.index]
        effects = pd.concat([placebos, effects])
    return effects.rename_axis("event_year").sort_index()


def cohort_sample(panel, first, last):
    """Keep focal cohorts and each later group's observations before its first conversion."""
    focal = panel["cohort"].between(first, last)
    later_control = (panel["cohort"] > last) & (panel["year"] < panel["cohort"])
    return panel.loc[focal | later_control].copy()


def average_total_effect(fit):
    """Read the package's average over treated group-years and its clustered interval."""
    row = fit["did_multiplegt_dyn"]["ATE"].loc["Average_Total_Effect"]
    if not all(isfinite(row[col]) for col in ["Estimate", "SE", "LB CI", "UB CI", "Switchers"]):
        raise ValueError("The package could not estimate the average effect and its interval.")
    return dict(estimate=float(row["Estimate"]), se=float(row["SE"]),
                lower95=float(row["LB CI"]), upper95=float(row["UB CI"]),
                treated_group_years=int(row["Switchers"]))
