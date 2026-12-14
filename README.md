# Residential Construction on Vacant Land and Shooting Incidents in Chicago

**[Project manifest](MANIFEST.md)** covers the paper, parcel viewer, site, source data, private storage and archive. On the research computer, open the local inventory at `metadata/workspace/index.html` to compare files with the recorded GitHub revision.

**Current site-state research uses [V13](model/v13.md).** The private viewer, labels and model inputs share one verified edition covering 498,836 plots. The replication instructions below remain tied to the published V12 paper and its 488,506 CMAP 2010 plots.

**Jacob Miller · Department of Economics, University of Illinois Chicago · 2026 master's thesis**

[Read the paper (PDF)](paper/replication/Paper.pdf) · [Read in a browser](paper/paper.html) · [Open the replication notebook](paper/replication/Replication.ipynb)

[Visit After Infill](https://afterinfill.com/) · [Website source and preview instructions](sites/chicago-land/README.md)

When housing construction begins on previously vacant land, how do shootings change? The paper uses annual aerial imagery and administrative records to follow 488,506 Chicago plots from 2010 through 2025. Across the 621 block groups where construction began during follow-up, it estimates 0.128 fewer shooting incidents per block group per year (95% confidence interval for the difference −0.242 to −0.015).

## 1. Reproduce the machine-learning model

Start with a sixteen-year example, then fit or apply the released V12 model. The imagery workflow accepts an archive in Google Cloud Storage, the original county tiles shared through Google Drive, or a fresh download from Cook County. The parcel viewer lets you inspect the aerials alongside a plot's predicted history.

[Model instructions](model/README.md) · [Imagery sources](model/imagery.md) · [Explore a parcel offline](model/example/fillmore-history.html)

## 2. Reproduce the paper

The paper packet includes the decoded parcel histories, shooting records, geographic crosswalks, and other inputs used in the analysis. You can start here with the released data or bring in histories from the model workflow. From the repository root, verify the packet with Python 3.12 or later.

```sh
python paper/reproduce.py check
```

[Paper instructions](paper/README.md) · [Data guide](paper/replication/Data%20guide.html) · [Executed analysis](paper/replication/Start%20here.html)

To extend the study, collect the new imagery and administrative records in a dated edition and compare the overlapping years against the published results. [Adding an observation year](model/updates.md)

For ongoing research, keep the manuscript and maintained model on `main`, use a branch to follow a new question, and tag the commit behind each paper edition. [Research workflow](docs/research-workflow.md) · [Publishing to GitHub and your website](docs/publication.md)
