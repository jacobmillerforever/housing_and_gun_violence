# Historical exhibit builders

For current work, edit the manuscript and run the [paper workflow](README.md) from the active repository. The [replication notebook](replication/Replication.ipynb) reconstructs the published analysis using the accompanying tables and images.

The commands below record how earlier exhibits were produced. Treat them as historical evidence only. Do not execute these commands in the archived workspace. Its Windows junctions lead to live data, results and tools. Earlier source is in `archive/legacy-workspace/`. For a former output path, consult the local move journal at `archive/project-history/moves.csv` on the research computer. Use the [project manifest](../MANIFEST.md) for maintained entry points.

## Original data and estimate commands

The population fetch caches 2020 Census block counts and internal points for Cook and DuPage counties. The introduction builder uses them to allocate the annual estimates in `output/data/chicago_block_group_population_and_housing_2010_2025.csv` to community areas. The other commands rebuild the V12 animation and descriptive exhibits. Review the prose against `exhibits/introduction-results.json` after changing inputs.

```powershell
.\.venv\Scripts\python scripts/fetch_paper_population_blocks.py
.\.venv\Scripts\python scripts/build_wilcox_animation.py --site wilcox --model V12
.\.venv\Scripts\python scripts/build_paper_introduction.py
```

To rebuild the full-window event-study figure and table from saved estimates, run the first command below. The second rebuilds the cohort contributions from the small block-group panel and verifies that each column sums to the corresponding citywide estimate.

```powershell
.\.venv\Scripts\python scripts/build_paper_full_window_exhibits.py
.\.venv\Scripts\python output/citywide-first-construction-cohorts/estimate.py
```

For the current citywide headline and its analytical interval, run `python paper/update.py estimate --data-dir paper/replication/data --through 2025` from the active repository. The historical full-window builder computed the pooled interval with a block-group jackknife.

The historical citywide fit and home-site checks are in `output/first-construction-full-window`. The adjusted models use `scripts/build_paper_linear_covariates.py`, which fits year-specific slopes in separate calendar-year calculations. The following command refreshes the saved exhibits, including the Hamlin Avenue history and the eight site-state illustrations. Each illustration uses the aerial from the manual review and the same year’s assessor records for that plot.

```powershell
.\.venv\Scripts\python scripts/refresh_paper_results.py
```

To rebuild just the parcel photographs and their assessor summaries, run `.\.venv\Scripts\python scripts/build_paper_construction_exhibits.py --images-only`.

The manuscript uses total assessed value per residential acre in 2010. The following commands rebuild the measure, the historical event studies, and the quartile map. Each matched home's assessment counts once. Each ground-level parcel contributes its acreage once, and eligible vacant lots contribute both assessed land value and acreage.

```powershell
.\.venv\Scripts\python output/construction-market-heterogeneity/land_value_per_sqft_2010.py
.\.venv\Scripts\python output/construction-market-heterogeneity/assessed_value_per_residential_acre.py
.\.venv\Scripts\python output/construction-market-heterogeneity/price_quartile_event_studies.py --prices assessment-per-acre
.\.venv\Scripts\python scripts/build_paper_block_group_geography.py
```

For the manuscript’s cohort figure, lower- and upper-value comparison, and quartile results, run `python paper/reproduce.py run` from the active repository. The notebook fits the authors’ event study to each cohort, gives the two value halves the same observed cohort weights, and pools the quartiles with `trends_nonparam=["quartile"]`. The value comparisons use analytical standard errors clustered by block group. The historical value-comparison builders use a jackknife.

The earlier sale-price comparison and the sale records used for assessment validation can be reproduced with the following commands.

```powershell
.\.venv\Scripts\python scripts/fetch_shooting_market_inputs.py --pooled-sales
.\.venv\Scripts\python scripts/fetch_shooting_market_inputs.py --pooled-parcels
.\.venv\Scripts\python scripts/build_pooled_market_prices.py
.\.venv\Scripts\python output/construction-market-heterogeneity/estimate.py
```

In the sale-price analysis, `price_main` uses the pooled prices and `price_2010_only` reproduces the original single-year comparison in `market-comparisons.csv`. The auxiliary check matching on city side and prior shootings requires two controls in each price-by-side-by-shootings cell for the delete-one confidence interval. Two lower-price 2023 West Side switchers had only one such control. The auxiliary check and its comparator omit these two focal groups and use the same focal groups at onset and year +1.

For the five-inventory 2025 vacancy figure and ownership table, run `scripts/build_vacancy_2025_exhibit.py` with the project Python. It checks the released 2010 cohort and V12 histories against their hashes and reads the supplemental scores, ownership links, and rail decisions. The full plot roster, screen, and summary are in `output/vacancy-2025-five-inventories`. To rebuild the upstream inputs, run the following in order. The tensor and aerial steps require read access to the archived imagery project.

```powershell
.\.venv\Scripts\python scripts/vacancy_2025_roster.py
.\.venv\Scripts\python scripts/vacancy_2025_inputs.py
.\.venv\Scripts\python scripts/score_vacancy_2025.py stage
.\.venv\Scripts\python scripts/score_vacancy_2025.py score
.\.venv\Scripts\python scripts/vacancy_2025_owners.py
.\.venv\Scripts\python scripts/vacancy_2025_rail_checks.py
.\.venv\Scripts\python scripts/vacancy_2025_rail_checks.py --operators
.\.venv\Scripts\python scripts/build_vacancy_2025_exhibit.py
```

The archived plot-by-plot aerial decisions are in `config/vacancy_2025_rail_review.csv`. Run `scripts/review_vacancy_2025_rail.py` with no argument, with `--extra`, and with `--operators` to reproduce the review sheets.
