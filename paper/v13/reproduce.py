"""Check the current paper packet, reproduce its estimates and write readable CSVs."""
import argparse
import hashlib
from importlib.metadata import version
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"


def verify():
    """Verify distributed files using only Python's standard library."""
    names = set()
    for line in (HERE / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        expected, name = line.split("  ", 1)
        path = (HERE / name).resolve()
        if not path.is_relative_to(HERE) or name in names:
            raise ValueError(f"Invalid entry {name}")
        names.add(name)
        raw = path.read_bytes()
        if path.suffix not in {".pdf", ".gz"}:
            raw = raw.replace(b"\r\n", b"\n")
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError(f"Checksum mismatch for {name}")
    if not {"Paper.pdf", "data/panel.csv.gz", "Replication.ipynb", "main.py"} <= names:
        raise ValueError("Incomplete release manifest")
    print(f"Verified {len(names)} distributed files.")


def check_tables(tables):
    """Compare recomputed rows to published benchmarks, never used in estimation."""
    import pandas as pd
    for name, table in tables.items():
        frame = table.reset_index(drop=isinstance(table.index, pd.RangeIndex))
        target = pd.read_csv(HERE / "reference" / (name + ".csv"))
        if name == "spillovers":
            # This column also contains the summary label "All post years".
            frame["event_year"] = frame.event_year.astype(str)
        pd.testing.assert_frame_equal(frame, target, check_dtype=False, check_exact=False,
                                      rtol=1e-8, atol=1e-9, obj=name)
    print(f"Matched {sum(map(len, tables.values()))} rows in {len(tables)} reference tables.")


def check_main(core):
    import numpy as np
    h, s, total = core["headline"], core["sample"], core["impact"]
    np.testing.assert_array_equal(
        [s["eligible"], s["switches"], s["never"], h["treated_group_years"],
         total["plots"]["dose"], total["plot_years"]["dose"]],
        [2094, 527, 1567, 4356, 1857, 13555])
    np.testing.assert_allclose(
        [h["estimate"], h["se"], h["lower95"], h["upper95"], core["pre_p"], total["avoided"],
         total["plots"]["estimate"], total["plot_years"]["estimate"]],
        [-.13039076578339, .055699519314, -.239559817595, -.021221713972, .451403784002,
         567.98217575246, -.30586008387316, -.04190204173755], atol=1e-9, rtol=1e-8)
    check_tables({key: core[key] for key in ("event", "cohort_event")})


def summary(core):
    import pandas as pd
    h, effect = core["headline"], core["impact"]
    return pd.DataFrame.from_dict({
        "Treated group-year": dict(h, dose=h["treated_group_years"]),
        "Converted plot": effect["plots"], "Converted plot-year": effect["plot_years"],
    }, orient="index").rename_axis("Unit")[["dose", "estimate", "se", "lower95", "upper95"]]


def save(tables):
    import pandas as pd
    RESULTS.mkdir(exist_ok=True)
    for name, frame in tables.items():
        frame.to_csv(RESULTS / (name + ".csv"), index=not isinstance(frame.index, pd.RangeIndex))


def run(main_only=False, draw=True):
    if version("py-did-multiplegt-dyn") != "0.1.8":
        raise RuntimeError("Install the estimator in requirements.txt for this edition.")
    import main
    import descriptive
    import pandas as pd
    import supplement
    print("Reconstructing first construction from grouped histories.", flush=True)
    tables = descriptive.run()
    panel = main.load_panel()
    print("Fitting the citywide and cohort event studies.", flush=True)
    core = main.estimate(panel)
    check_main(core)
    tables.update({key: core[key] for key in ("event", "composition", "cohort_event")})
    tables["effects"] = summary(core)
    totals = {k: v for k, v in core["impact"].items() if not isinstance(v, dict)}
    tables["impact"] = pd.Series(dict(totals, joint_pre_p=core["pre_p"]), name="value").to_frame()
    tables["assumptions"], tables["valuation"] = supplement.valuation(core["impact"])
    print(tables["effects"].round(6).to_string())
    print(f"Estimated reduction over follow-up {totals['avoided']:.1f} incidents.")
    save(tables)
    if not main_only:
        import robustness
        print("Fitting subgroup, spatial and alternative outcome models.", flush=True)
        extra = robustness.run()
        check_tables(extra)
        tables.update(extra)
        tables["locations"], tables["recent_sales"] = supplement.locations()
        save(tables)
        if draw:
            import figures
            figures.draw_all(panel, core, extra)
    print(f"Wrote {len(tables)} tables to results/.")
    return tables


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check-only", action="store_true", help="Verify the download without analysis packages")
    group.add_argument("--switchers-only", action="store_true",
                       help="Write first conversions for 2011–2025 and the event-study cohorts without estimation")
    group.add_argument("--main-only", action="store_true", help="Run the descriptive and main analyses only")
    group.add_argument("--no-figures", action="store_true", help="Fit every model and omit the PNG files")
    args = parser.parse_args()
    verify()
    if args.switchers_only:
        import descriptive
        audit = descriptive.first_year_tables(descriptive.treatment())
        save(audit)
        print(audit["first_year_cohorts"].to_string())
        print("Wrote first_year_groups.csv, first_year_cohorts.csv and switchers.csv to results/.")
    elif not args.check_only:
        run(main_only=args.main_only, draw=not args.no_figures)
