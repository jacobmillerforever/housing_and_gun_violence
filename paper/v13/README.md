# Residential Construction on Vacant Land and Shooting Incidents in Chicago

**Jacob Miller · V13 r8 · Chicago, 2010–2025**

[Paper](Paper.pdf) · [Code and results](Replication.ipynb) · [Download the complete packet](https://raw.githubusercontent.com/jacobmillerforever/housing_and_gun_violence/paper-2010-2025-v13-r8/paper/v13-replication.zip)

The paper estimates **0.136 fewer shooting incidents per treated block group per year**. Across 532 switching block groups and 4,419 treated group-years, the estimate is −0.1364, with a block group clustered standard error of 0.0552 and a 95% confidence interval of −0.2446 to −0.0281. The implied total is 603 fewer shooting incidents.

The replication uses the reviewed plot histories behind the paper and all its appendices. Appendix A compares the original predictions with manual classifications. The F1 score for detecting a conversion is 93.0% across 556 plots and 93.2% after omitting the 12 plots used to train the earlier image model. Exact start years match for 214 of the 248 reviewed conversions. See `classification.csv` for detection and `accuracy.csv` for timing.

## Read or run the notebook

[Replication.ipynb](Replication.ipynb) contains the Python analysis and its saved results. Run the first five code cells for the main estimate. The fifth calls the authors’ `DidMultiplegtDyn` estimator directly. The next two cells work through the 2016 cohort and check the estimate using all 105 cohort and follow-up year comparisons. The eight tables under `reference/` are opened only after estimation.

To recalculate the results, extract the ZIP and open a terminal in the folder containing `Replication.ipynb`. Use Python 3.12. The first command verifies the complete distribution. Run it before saving any edits.

```sh
python reproduce.py --check-only
python -m venv .venv
```

Activate the environment with `.venv\Scripts\Activate.ps1` in PowerShell or `source .venv/bin/activate` on macOS or Linux. Then run

```sh
python -m pip install -r notebook-requirements.txt
python -m jupyter lab Replication.ipynb
```

Restart the kernel and run all cells in order. Once the dependencies are installed, the notebook needs only `data/` and `reference/` beside it. It runs offline and contains its own analysis and plotting code. A full run writes 31 CSV tables to `results/` and 14 PNGs to `results/figures/`.

## Run from the command line

The scripts provide a second way to reproduce the same results. With the environment active, run

```sh
python -m pip install -r requirements.txt
python reproduce.py
```

For only the sample, citywide estimates, cohort decomposition and valuation, use `python reproduce.py --main-only`. To run all models without drawing figures, use `python reproduce.py --no-figures`.

## Find a result

| In the paper | What to inspect in `results/` |
| --- | --- |
| Figure 1 and Tables 1–2 | `community.csv`, `wilcox.csv`, `wilcox_ownership.csv`, `ownership.csv`, `vacancy.csv` |
| Tables 3–5 and Figure 4 | `transitions.csv`, `pretreatment.csv`, `sample.csv`, `switchers.csv`, `geography.csv` |
| Main effect, Figures 5–6 and Table 9 | `effects.csv`, `impact.csv`, `event.csv`, `cohort_event.csv` |
| Figures 7–8 and Table 6 | `locations.csv`, `recent_sales.csv`, `homicide.csv` |
| Appendix A, Table 8 and Figure 9 | `annual.csv`, `eligibility.csv`, `review.csv`, `confusion.csv`, `accuracy.csv`, `classification.csv` |
| Vacancy and assessed value, Figures 10–13 and Tables 10–11 | `quartiles.csv`, `quartile_events.csv`, `coverage.csv` |
| Figures 14–16 | `spillovers.csv`, `outcomes.csv`, `outcome_events.csv` |
| Appendix C | `assumptions.csv`, `valuation.csv` |

## How treatment is reconstructed

[descriptive.py](descriptive.py) follows the **488,506 plots in the 2010 CMAP cohort** for 16 years. Annual states use human decisions where available and V13 otherwise. It applies the paper’s vacancy and completion criteria to grouped sequences. The first qualifying start sets the block group’s treatment year. A direct transition to housing counts in the first year housing appears. If construction intervenes, the first construction year counts.

The study records 2,435 conversions. The 62 block groups with first construction in 2011 lack an untreated baseline. The remaining 2,105 groups include 532 switchers and 1,573 groups with no qualifying conversion through 2025. Complete 16-year human reviews cover all 783 first-year plots, including ties, in the estimation sample and all 143 first plots in the excluded cohort. The per-plot estimates cover 1,893 conversions and 13,852 converted plot-years. Of these conversions, 1,126 have complete manual histories. The other 767 use model classifications for at least one year. The 2025 ownership statistics draw on the separate population from five CMAP inventories.

[main.py](main.py) fits the de Chaisemartin and D’Haultfœuille dynamic difference-in-differences estimator with `py-did-multiplegt-dyn==0.1.8`. It uses the authors’ analytical covariance clustered by block group. Event year 0 marks the start of construction and −1 is the omitted year. The program checks that independently estimated cohort contributions recover the pooled event path.

[robustness.py](robustness.py) estimates the subgroup comparisons, alternatives to reported shootings and spatial effects. The spatial specification uses the paper’s imputation procedure and a delete-one-community-area jackknife. The estimator can warn about the joint post-treatment F-test for the lowest assessed-value quartile. The paper reports individual estimates and intervals and a separate joint pre-treatment test.

[supplement.py](supplement.py) computes the public-sale comparisons and the mortality-benefit calculation. [figures.py](figures.py) draws the analytical figures. [reproduce.py](reproduce.py) compares the newly fitted results to saved benchmarks under `reference/`, including the 21 citywide event estimates, 105 cohort-by-horizon estimates and 339 rows for the subgroup, spatial and alternative outcome analyses. These files are used only to check results.

The vacancy and assessed-value analyses use the 2010 distribution of each measure across eligible block groups. The nine groups without study plots have no vacancy share. All 863 groups with zero initial vacancy stay in the first quartile. The assessed-value sample excludes 26 groups without a matched home. Both samples retain all 532 switchers.

Appendix C compares the annual mortality benefit of \$120,881 per plot in 2024 dollars with the City’s maximum contribution of \$315,256 per plot under the 2025 North Lawndale agreement. Using the stated 2025 amounts for construction and land, the estimated time to cover the investment is approximately 2.6 years (1.5–12.6 years using the bounds on the shooting estimate).

## Data guide

CSV files ending in `.gz` are gzip-compressed. Read `group` as a 12-character census block group GEOID. Observation years are calendar years. Missing values indicate unavailable measurements or denominators. A zero in the annual panel is a count of zero.

| Files in `data/` | Contents |
| --- | --- |
| `histories.csv.gz` | Counts of plots by block group and 16 annual states in chronological order. Some sequences represent one plot. Ten plots lack a block group and count only in citywide land-use totals. |
| `review_counts.csv` | Annual counts of complete 16-year reviews among conversions and the plots establishing each group’s first date. The 2011 row covers the excluded cohort. Later rows cover the estimation sample. |
| `panel.csv.gz`, `city.csv` | Annual construction starts and shooting incidents in 2,167 groups, plus citywide shootings and deaths. The city totals include incidents without a study group. |
| `baseline.csv.gz`, `community.csv` | Group-level population, age sums, demographic counts, income, land, permits and distance to downtown. Community-area totals include resident-years, victims and vacant plot-years. |
| `ownership.csv`, `setting.json` | 2025 ownership and tax status, sample screens, Wilcox totals, street rankings, and aggregate land-area comparisons. |
| `validation.json` | Tabulated counts of manual reviews, annual classification errors, conversion timing, and conversion detection with and without the 12 plots used by the earlier image model. |
| `robustness.csv.gz`, `sales.csv` | Historical homicide burden, assessed values, areas in square feet, baseline plot and vacancy counts, and group indicators for City and Land Bank sales linked to first conversions. |
| `neighbors.csv.gz`, `block_group_maps.csv.gz`, `community_areas.csv.gz` | Undirected group adjacency pairs and polygon boundaries in well-known text. |
| `shotspotter.csv.gz`, `proactive.csv.gz` | Annual counts for covered groups and years in the 2018–2023 alert and 2022–2025 call analyses. |

The state codes are R for housing, V for unused vacant land, C for construction or demolition, Y for side yard, A for accessory structure only, O for other active open land, N for a nonresidential building, B for a building of unknown use and X for outside scope. See Appendix A for definitions and source documentation.

## Scope and provenance

The public analysis starts with grouped land-use histories and administrative counts. It reconstructs treatment and estimates from these inputs. It does not retrain the classifier, repeat individual reviews, geocode source records or reconstruct parcel ownership links. The street ranking, validation, tax comparisons and parcel-area bounds start from aggregated counts or areas. The parcel maps in Figures 2–3 and the photographs in Table 7 are available in the PDF. The underlying imagery, precise incident locations, parcel identifiers and individual review records are excluded from this packet.

The [repository tag](https://github.com/jacobmillerforever/housing_and_gun_violence/tree/paper-2010-2025-v13-r8) identifies this edition. `SHA256SUMS` covers the distributed code, paper, notebook, data and reference tables.
