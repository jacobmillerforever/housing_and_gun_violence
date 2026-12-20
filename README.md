# Residential Construction on Vacant Land and Shooting Incidents in Chicago

**Jacob Miller · Department of Economics, University of Illinois Chicago · 2026**

[**Read the paper**](paper/v13/Paper.pdf) · [**Download the replication ZIP**](https://raw.githubusercontent.com/jacobmillerforever/housing_and_gun_violence/paper-2010-2025-v13-r2/paper/v13-replication.zip) · [View the executed notebook](paper/v13/Replication.ipynb)

How do shootings change when housing construction begins on previously vacant land? The study follows 488,506 Chicago plots from 2010 through 2025. Across 527 census block groups with a first conversion during follow-up, the estimated change is **−0.130 shooting incidents per block group per year** (95% confidence interval −0.240 to −0.021). That amounts to an estimated 568 fewer incidents over 4,356 treated block-group years.

## Reproduce the current paper

The [V13 replication guide](paper/v13/README.md) links each result to its data and code. The packet contains the paper, grouped land-use histories, annual shooting counts, other analysis inputs and an executed Python notebook. The code reconstructs the timing of first construction, estimates the event studies and checks the results against the paper. The public packet starts after classification and review.

From the repository root, in a Python 3.12 environment, run

```sh
python paper/v13/reproduce.py --check-only
python -m pip install -r paper/v13/requirements.txt
python paper/v13/reproduce.py
```

The [first-conversion audit](paper/v13/README.md#check-all-first-conversions-including-2011) covers 600 switching groups. It includes the 73 groups first treated in 2011, which lack an untreated baseline for the event study. Run `python paper/v13/reproduce.py --switchers-only` to check the group and cohort counts.

The [After Infill website](https://afterinfill.com/) offers the paper, map and cohort-by-cohort switcher review to readers with a password. The PDF and replication files here are public.

## Editions

| Edition | Materials |
| --- | --- |
| [Current · V13](https://github.com/jacobmillerforever/housing_and_gun_violence/tree/paper-2010-2025-v13-r2) | [Paper](paper/v13/Paper.pdf) · [Analysis and data](paper/v13/) · [Notebook](paper/v13/Replication.ipynb) |
| [Previous · V12](https://github.com/jacobmillerforever/housing_and_gun_violence/tree/paper-2010-2025-v12) | [Earlier paper](paper/replication/Paper.pdf) · [Frozen replication](paper/replication/) · [V12 model](model/README.md) · [Earlier website source](sites/chicago-land/README.md) |

Each edition uses its own treatment histories and sample. The current paper uses reviewed decisions where available and V13 for the remaining annual states. The earlier V12 files remain available for the original study.
