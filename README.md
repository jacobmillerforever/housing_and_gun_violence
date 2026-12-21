# Residential Construction on Vacant Land and Shooting Incidents in Chicago

**Jacob Miller · Department of Economics, University of Illinois Chicago · 2026**

[**Read the paper**](paper/v13/Paper.pdf) · [**Download the replication ZIP**](https://raw.githubusercontent.com/jacobmillerforever/housing_and_gun_violence/paper-2010-2025-v13-r8/paper/v13-replication.zip) · [Read the code and results](paper/v13/Replication.ipynb)

How do shootings change when housing construction begins on previously vacant land? The study follows 488,506 Chicago plots from 2010 through 2025. Across 532 census block groups with a first conversion during follow-up, the estimated change is **−0.136 shooting incidents per block group per year** (95% confidence interval −0.245 to −0.028). That amounts to an estimated 603 fewer incidents over 4,419 treated block-group years.

## Reproduce the current paper

Open the [replication notebook](paper/v13/Replication.ipynb) to see the Python code and its results together. It reconstructs first construction from the reviewed land-use histories and shows the call to the authors’ `DidMultiplegtDyn` estimator, including the comparison window and clustering by census block group. The first five code cells reproduce the main estimate. The next two show the 2016 cohort comparison and check the estimate directly from shooting counts across all 105 cohort and follow-up year combinations. The [replication guide](paper/v13/README.md) links each result to the corresponding table or figure.

To run the notebook from the repository root in a Python 3.12 environment, use

```sh
python paper/v13/reproduce.py --check-only
python -m pip install -r paper/v13/notebook-requirements.txt
python -m jupyter lab paper/v13/Replication.ipynb
```

For a command-line run, install `paper/v13/requirements.txt` and run `python paper/v13/reproduce.py`. Both routes start after classification and manual review.

The study excludes 62 block groups with a first conversion in 2011 because they lack an untreated baseline. All 783 plots that establish the first conversion year in the estimation sample and all 143 in the excluded cohort have complete human reviews, including ties.

The [After Infill website](https://afterinfill.com/) offers the paper, map and cohort-by-cohort switcher review without a password.

## Editions

| Edition | Materials |
| --- | --- |
| [Current · V13](https://github.com/jacobmillerforever/housing_and_gun_violence/tree/paper-2010-2025-v13-r8) | [Paper](paper/v13/Paper.pdf) · [Analysis and data](paper/v13/) · [Notebook](paper/v13/Replication.ipynb) |
| [Previous · V12](https://github.com/jacobmillerforever/housing_and_gun_violence/tree/paper-2010-2025-v12) | [Earlier paper](paper/replication/Paper.pdf) · [Frozen replication](paper/replication/) · [V12 model](model/README.md) · [Earlier website source](sites/chicago-land/README.md) |

Each edition uses its own treatment histories and sample. The current paper uses reviewed decisions where available and V13 for the remaining annual states. The earlier V12 files remain available for the original study.
