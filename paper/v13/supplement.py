"""Where construction occurred, documented public land sales and Appendix C."""
from pathlib import Path
import numpy as np
import pandas as pd

DATA = Path(__file__).resolve().parent / "data"


def locations():
    """Each sale flag covers all manually confirmed plots tied for first in a group."""
    import descriptive
    import robustness
    first = descriptive.baseline()
    if "group" in first:
        first = first.set_index("group")
    rank = robustness.baseline()
    flags = pd.read_csv(DATA / "sales.csv", dtype={"group": str}).set_index("group")
    df = first.loc[first.cohort.between(2012, 2025)].copy()
    if not flags.index.is_unique or set(flags.index) != set(df.index) or not flags.isin([0, 1]).all().all():
        raise ValueError("Expected one city and one Land Bank indicator per switching group")
    df = df.join(flags).join(rank[["high_burden", "assessed_quartile"]])
    if df[["high_burden", "assessed_quartile", "miles_downtown", "permits"]].isna().any().any():
        raise ValueError("Incomplete characteristics for a switching group")
    df["period"] = np.where(df.cohort < 2020, "2012–2019", "2020–2025")
    df["lower_half"] = df.assessed_quartile <= 2
    df["any_sale"] = (df.city + df.land_bank) > 0
    by_period = df.groupby("period").agg(
        groups=("cohort", "size"), lower_half=("lower_half", "sum"),
        lower_half_pct=("lower_half", "mean"), mean_miles=("miles_downtown", "mean"),
        median_permits=("permits", "median"), median_vacant=("vacant_2011", "median"),
        mean_shootings=("shootings_2010", "mean"), city=("city", "sum"),
        land_bank=("land_bank", "sum"), any_sale=("any_sale", "sum"),
        sale_pct=("any_sale", "mean"), higher_burden_pct=("high_burden", "mean"))
    pct = by_period.columns.str.endswith("_pct")
    by_period.loc[:, pct] *= 100
    recent = df.loc[df.cohort >= 2020].groupby("any_sale").high_burden.agg(["size", "sum", "mean"])
    recent.columns = ["groups", "higher_burden", "higher_burden_pct"]
    recent["higher_burden_pct"] *= 100
    np.testing.assert_array_equal(by_period[["groups", "lower_half", "city", "land_bank", "any_sale"]],
                                  [[332, 83, 10, 0, 10], [195, 123, 10, 18, 28]])
    np.testing.assert_array_equal(recent.higher_burden_pct.round(), [67, 89])
    return by_period, recent


# HHS, Standard Values for Regulatory Analysis (2025), table 1. The mortality
# risk reduction and the project costs are both expressed in 2024 US dollars.
VSL = 13_600_000
CPI_U = {2024: 313.689, 2025: 321.943}
# Chicago redevelopment agreement 340454, section 3.13(a) and Exhibit A.
LOT_VALUES = (15_600, 18_714, 12_485, 12_474, 18_710, 18_819, 10_000)
SUBSIDY = 2_100_000
PRICE_PER_LOT = 1


def valuation(impact):
    """Apply the full-window plot-year estimate and its clustered 95% interval."""
    counts = pd.read_csv(DATA / "city.csv").query("2011 <= year <= 2025")
    incidents, deaths = int(counts.shootings.sum()), int(counts.deaths.sum())
    x = impact["plot_years"]
    if (incidents, deaths, x["dose"]) != (37760, 7714, 13555):
        raise ValueError("Check the time window or the plot-year denominator")
    if not x["lower95"] <= x["estimate"] <= x["upper95"] < 0:
        raise ValueError("A finite two-sided payback interval requires both bounds below zero")
    factor = CPI_U[2024] / CPI_U[2025]
    land = (sum(LOT_VALUES) - len(LOT_VALUES) * PRICE_PER_LOT) * factor
    grant = SUBSIDY * factor
    per_plot = (grant + land) / len(LOT_VALUES)
    per_incident = VSL * deaths / incidents
    benefits = np.array([-x["estimate"], -x["upper95"], -x["lower95"]]) * per_incident
    # Reciprocals reverse the interval. Only the shooting estimate varies.
    years = per_plot / benefits[[0, 2, 1]]
    assumptions = pd.Series({
        "Shooting incidents": incidents, "Deaths": deaths,
        "Deaths per incident": deaths / incidents, "Dollars per prevented incident": per_incident,
        "Maximum subsidy": grant, "Land net of sale price": land,
        "City contribution": grant + land, "City contribution per building": per_plot,
        "Mean years of follow-up": x["dose"] / impact["plots"]["dose"],
    }, name="Value")
    results = pd.DataFrame([benefits, years], columns=["Estimate", "Lower 95%", "Upper 95%"],
                           index=["Annual benefit per plot (2024 USD)", "Years to cover the investment"])
    np.testing.assert_array_equal(benefits.round(), [116418, 19095, 213742])
    np.testing.assert_array_equal(years.round(1), [2.6, 1.4, 16.1])
    return assumptions, results
