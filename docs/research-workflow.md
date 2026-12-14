# Working on the study

Start with the [project manifest](../MANIFEST.md) before changing branches, datasets or releases. Check the private inventory for unpublished work. Keep the current source selection, live labels, published inputs and website deployment independent. Follow the manifest's promotion procedure for new provider vintages.

For site-state work, follow [the V13 data guide](../model/v13.md). Branches share ignored local data. The checked-in source lock identifies the approved input edition, and the private manifest identifies the exact label snapshot. Use the archive only to explain earlier methods.

Use `main` for the version of the model and paper you would hand to a reader. A Git branch lets you pursue a question in the same checkout, with the same data, and return to the paper whenever you want. A Git tag names the exact commit behind a paper edition.

In the author's checkout, `archive/legacy-workspace/` holds the earlier experiments and their original scripts. The local archive guide is `archive/README.md`. Existing data and saved outputs are shared across branches, so give each new run its own output directory. The archive and bulk data need their own backup alongside the Git repository.

## Follow a tangent

Suppose you want to know whether permit dates tend to lead the first construction visible in the aerials. From the repository root, start a branch and a folder for that question.

```sh
git switch main
git switch -c explore/permit-timing
mkdir experiments/permit-timing
```

Keep the notebook or script and a short note in that folder. Record the input edition, the specifications you tried, and the command that produced the result. Note which checks you planned beforehand and which arose from looking at the data. Put downloads, model fits and generated tables in `runs/permit-timing/`. A few lines about a null result or a dead end can save you a day the next time it comes up. See the [experiment note example](../experiments/README.md).

To pause, save the work on the branch and switch back. These commands assume you have added a note or code to the folder.

```sh
git add experiments/permit-timing
git diff --cached --stat
git commit -m "Compare permit dates with visually dated construction"
git switch main
```

Return with `git switch explore/permit-timing`. An unmerged branch can stay local. Push an individual branch when you want others with access to the GitHub repository to see the work. Use a private backup for unpublished branches or data that need narrower access.

## Bring a finding into the paper

1. On the exploration branch, move the part you want to maintain into `model/` for parcel classification or `paper/` for empirical analysis. Expose it through the relevant workflow. For example, a permit-timing sensitivity analysis belongs alongside the paper estimator and should name the event-date definition it uses.
2. Rerun the affected analysis. Record the sample size, the estimate under each definition, and what changed in the text or figure. A change to a model deserves the bundled parcel example and, for a new citywide result, new scored histories and a paper run using those histories.
3. Make a separate promotion commit containing the durable code, the research decision, and the revised manuscript. Give it a descriptive message and note its commit hash. Start a new branch from `main` and bring over that one commit. This keeps the exploratory notes on their original branch and lets you test whether the paper still depends on a scratch file.

```sh
git switch main
git switch -c paper/permit-timing
git cherry-pick PROMOTION_COMMIT_HASH
git diff main...HEAD --stat
```

Run the checks below on this branch. Once the result is ready, merge it through a pull request or merge it locally. The ZIP builds from the chosen Git revision and omits per-question experiment folders.

## Check and release an edition

Run the following from the repository root. The first two commands verify the released artifacts using Python 3.12's standard library. The third uses the authors' py-did-multiplegt-dyn package in the paper environment to recompute the published estimate and confidence interval, and checks which model produced the paper's histories. GitHub Actions runs these checks on pull requests to `main` and pushes to `main`.

```sh
python model/reproduce.py check
python paper/reproduce.py check
python tests/test_paper_headline.py
```

Before releasing a revised paper, execute the [full notebook](../paper/README.md). When a new year becomes available, give its inputs and results a distinct edition and compare the overlapping years with the previous one. Preserve the previous release tag and data receipts. [Annual data updates](../model/updates.md)

Tag the tested commit on `main` when you are ready to cite or distribute it. For example, `git tag -a paper-v1.0 -m "Chicago construction and shootings, 2010–2025"` names a first edition. Build its ZIP with `python scripts/package_release.py public --ref paper-v1.0`. After configuring GitHub, `git push origin paper-v1.0` publishes that tag. Keep bulk imagery and input bundles in the appropriate shared storage and record their versions with the release. [Publishing instructions](publication.md)
