# Residential Construction on Vacant Land and Shooting Incidents in Chicago

## Current paper · V13

[Paper](v13/Paper.pdf) · [Replication guide](v13/README.md) · [Code and results](v13/Replication.ipynb) · [Replication ZIP](https://raw.githubusercontent.com/jacobmillerforever/housing_and_gun_violence/paper-2010-2025-v13-r8/paper/v13-replication.zip)

The current study follows 532 switching block groups and estimates 0.136 fewer shooting incidents per treated group per year. The [notebook](v13/Replication.ipynb) shows the full analysis and results in one place. The V13 folder contains the complete public packet. To verify it from the repository root, run `python paper/v13/reproduce.py --check-only`. To build its ZIP, run `python scripts/package_release.py paper`.

## Previous paper · V12

The remaining instructions cover the original manuscript, HTML files and `replication/` folder. All figures and counts below refer to V12.

**Jacob Miller · Master's thesis, Department of Economics, University of Illinois Chicago · 2026**

How did shootings change after housing construction began on previously vacant land? Across 621 Chicago census block groups with a first conversion, the estimated difference was **−0.128 shooting incidents per block group per year** during follow-up (95% CI −0.242 to −0.015). The study follows a fixed cohort of 488,506 residential plots from 2010 through 2025.

**[Read the paper (PDF)](replication/Paper.pdf)** · [HTML manuscript](paper.html) · [Browse the calculations by figure and table](replication/Start%20here.html) · [Data guide](replication/Data%20guide.html) · [Review vacant-to-housing switches by cohort](replication/Switcher%20plots.html)

## Reproduce the V12 paper

The [replication notebook](replication/Replication.ipynb) starts with one classified state per plot and year, joins construction histories to block groups and shooting records, and reconstructs the paper's figures, tables, and appendices. The [data folder](replication/data/) contains its analysis inputs and illustrated aerials. The notebook runs offline after installation. The published model histories are included, so readers can start here directly.

Run the following from the repository root in a Python 3.12 virtual environment.

```sh
python -m pip install -r paper/replication/requirements.txt
python paper/reproduce.py check
python paper/reproduce.py run
```

`check` uses the Python standard library to compare all 56 packet files with the [release manifest](release.json). `run` executes all 61 code cells and saves a fresh notebook to `paper/build/Replication.ipynb`. It checks the estimates, standard errors, and intervals for the citywide analysis, the within-quartile pooled analysis, and the lower-minus-upper difference among recent switchers. The headline uses **5,207 treated block-group years**. To step through the analysis interactively, open `paper/replication/Replication.ipynb` in JupyterLab with the same Python environment.

To build the standalone submission ZIP from these 56 files, run `python scripts/package_release.py paper --edition v12`. The command verifies each file against the manifest and writes `output/Chicago housing replication.zip`. Extract the ZIP and open **Start here.html** inside the **Chicago housing replication** folder.

The parcel directory opens each switching plot in the online atlas at its first construction year. It distinguishes plots that set treatment timing from subsequent conversions and the 2011 baseline groups. Run `python paper/build_switcher_index.py` to regenerate the directory and the website review roster from the packaged histories, geography, matched PINs and property addresses.

The replication tables retain the three source-specific owner classifications, deed dates, parcel links and agency seller codes. The CHA flag comes from the exemption-roll name. To rebuild the three tables from the original name-bearing study extracts, run `python paper/prepare_ownership.py ORIGINAL_EXTRACT_DIR OUTPUT_DIR`. Use a separate output directory. The [preparation code](prepare_ownership.py) includes the original name-matching rules.

## Use a model release

The [model workflow](../model/README.md) produces a verified Parquet file with one decoded history per plot. The paper uses those states along with plot geography, outcome records, and administrative inputs. Install the Parquet reader for the conversion command.

```sh
python -m pip install pyarrow
python paper/update.py histories --model-dir runs/v12-rescored --output paper/build/v12/plot_histories.csv
python paper/reproduce.py run --histories paper/build/v12/plot_histories.csv --output paper/build/v12/Replication.ipynb
python paper/update.py estimate --data-dir paper/replication/data --histories paper/build/v12/plot_histories.csv --through 2025
```

The conversion reads `SCORES_VERIFIED.json`, verifies the history file, then writes `plot_id,2010,...,2025` in plot-ID order. For V12 the result matches the notebook's `plot_histories.csv` byte-for-byte. Its SHA-256 is `e6f9b269746025929e595a667649a0fc73f6aed0187e4bcb1af69f4a4d55b82f`. Both subsequent commands use the converted CSV. The last calculates the citywide estimate and its analytical block-group-clustered interval from four tables and prints the estimates, sample counts, and input hashes as JSON.

If a refit gives different predictions, `--histories` reruns the notebook with those histories and the other published inputs. Its output labels this as an alternative-input run and records input hashes in the executed notebook's metadata. For a complete model revision, regenerate the first-construction parcel roster, supplemental 2025 vacancy and ownership extracts, held-out predictions and model split, and other affected inputs in a separate copy of `replication/data/`. Pass that directory with `run --data-dir PATH`. The notebook covers the paper's original year window. The next section extends the citywide estimate to another end year.

## Extend follow-up when another year becomes available

Keep the published release in `paper/replication/`. Prepare each new vintage in its own directory, such as `paper/build/2026/`. The following example assumes the new model has scored complete 2010–2026 histories and that a complete 2026 shooting-victim release is available. Replace the three uppercase paths with the corresponding inputs.

1. Run the imagery and model workflow for the new vintage. Retain its roster, model lock and score receipt. The [model guide](../model/README.md) explains the training and inference requirements for the fixed 16-year V12 specification.
2. Export the full decoded histories. New imagery can show housing after construction already visible the previous year, changing the **earlier** onset date.
3. Copy `block_groups.csv` and `plot_geography.csv` from `paper/replication/data/` to the new directory if retaining the paper's plot roster and 2020 Census geography. Record any changes to the plot roster or geographic assignment in the new release.
4. Export the complete CPD victim CSV for the study period, including revisions to earlier records. The outcome builder accepts the portal CSV or the research pipeline's prepared `shooting_victims.parquet`. Supply the original 2020 Illinois block-group ZIP (`tl_2020_17_bg.zip`). The builder assigns each valid point to a study polygon, taking the lower GEOID on an exact boundary. [CPD victim records](https://data.cityofchicago.org/d/gumc-mgzr) · [2020 TIGER/Line boundaries](https://www.census.gov/geographies/mapping-files/time-series/geo/tiger-line-file.2020.html) · [Data guide](replication/Data%20guide.html)
5. Run the estimator with the latest **complete** follow-up year. It re-dates first construction across the full history, reconstructs incidents by police case, and updates each cohort's follow-up and comparison groups. It checks plot and geography IDs, state coverage, and the presence of victim records in every study month. Confirm annual source completeness against the provider's release dates.

```sh
python -m pip install pyarrow pyshp
python paper/update.py histories --model-dir NEW_SCORE_DIR --output paper/build/2026/plot_histories.csv
python -c "from pathlib import Path; from shutil import copy2; dest=Path('paper/build/2026'); copy2('paper/replication/data/block_groups.csv', dest); copy2('paper/replication/data/plot_geography.csv', dest)"
python paper/prepare_outcomes.py --victims CPD_VICTIMS_CSV --boundaries TIGER_ZIP --through 2026 --output paper/build/2026/shooting_victims.csv
python paper/update.py estimate --data-dir paper/build/2026 --through 2026
```

The new estimate is one part of a paper revision. The 2025 five-inventory vacancy and ownership maps use a different cohort from the longitudinal analysis. To extend those maps, collect the corresponding assessor and ownership rolls, deeds, inventory vintages, rail review, and supplemental scores described in the data guide. Update population denominators and the period-specific notebook tables for a new descriptive release. A fixed 2010 assessment, held-out test set, or historical sale needs its original vintage. Save the new input files, source dates, model identifiers, and hashes with the revision, then review the abstract, counts, captions, end-year follow-up, and appendices against its executed results.

## Build the manuscript

For a Word-like writing view on Windows, open **[Write paper.cmd](Write%20paper.cmd)**. Click a paragraph to edit, use the contents panel to jump between sections, or press Ctrl+K to find text. Figures and tables appear in place. The editor saves to the Quarto manuscript and appendix source files as you type. Ctrl+S saves immediately. On other platforms, run `python paper/writing/server.py` in the project environment and open `http://127.0.0.1:4322`.

Both appendices, the bibliography, print template, and figure assets accompany the [Quarto source](paper.qmd). With Quarto installed, run the following from the repository root.

```sh
quarto render paper/paper.qmd --to html
quarto render paper/paper.qmd --to typst
```

The commands produce `paper/paper.html` and `paper/paper.pdf`. On Windows, **Preview paper.cmd** starts the live HTML preview and **Render PDF.cmd** writes `paper/build/Paper.pdf`. The frozen reading copy is `paper/replication/Paper.pdf`. For exhibit authors with the full research workspace, the [original exhibit-building commands](exhibit-builders.md) identify intermediate inputs and scripts for individual figures.
