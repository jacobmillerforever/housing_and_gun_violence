# Where the study lives

The research computer has an offline inventory at `metadata/workspace/index.html` and a storage guide at `metadata/workspace/README.md`. Both files stay outside Git. Search by filename, provider, old location or service. Use **Saved on branch** for work saved outside main, **Local edits** for unpublished changes to main files and **Local only** for new working files. Private data and cloud assets have separate groups.

Three separate questions determine which files to use. Which population is being described? Which data and code produced it? Which version has actually been released? A later download, a Git checkout or a new website deployment never changes the answers for another workflow.

## Which copy to use

| Work | Entry point | Source of truth |
| --- | --- | --- |
| Current parcel inspection | [Parcel History Studio](model/viewer.py) or the launcher in `model/` | The local `data/site-state/CURRENT.json` selects one V13 manifest. Studio reads its search index, records, images, labels and only matching scores. |
| Annual review | [Switcher cards](scripts/review_switcher_site_states.py) | The open queue, split and evidence stay fixed. The live database is in `data/annotations/switcher_set_aside_annual_cards_v1/`. Private atlas drafts stay in `data/private/reviewer-labels/`. |
| Label snapshot and model inputs | [V13 guide](model/v13.md) and [reader](scripts/v13_data.py) | Within `data/site-state/v13/`, use `labels/`, `inputs/`, `images/` and `manifest.json` together. The immutable source checks are in [v13-sources.json](model/v13-sources.json). |
| Original provider records and inspection | [Sources](config/sources.yaml) and [selected runs](config/source-runs.json) | Exact retrieval receipts in `metadata/manifests/` select corresponding `data/raw/` and `data/interim/` editions. These include local crime imports and geographic supplements. |
| Published study | [Paper guide](paper/README.md), [packet](paper/replication/) and [file hashes](paper/release.json) | V12 histories and fixed CMAP 2010 IDs. The manuscript source is [paper.qmd](paper/paper.qmd). Put alternate results in `paper/build/`. |
| Released classifier | [V12 guide](model/README.md) and [model release](model/release/) | Released labels, split, weights and verification receipts. Original tables, tensor shards and image data require separate storage. |
| After Infill | [Site guide](sites/chicago-land/README.md) and [atlas inputs](sites/chicago-land/atlas-inputs.json) | The publication uses its own V12 panel and vacancy inventory. Authored files inside `sites/chicago-land/dist/` live beside generated layers. Preserve this directory. |
| Related research | [Experiments](experiments/README.md) and local `upstream/` | Keep question-specific notes, external repositories and patches separate. Save generated results by question and run under `runs/`. |
| Past methods | Local `archive/README.md` and move journals | History only. The historical viewer is available explicitly with `--historical`. No archived file fills a current gap. |

## How to avoid mixing editions

- **V13** includes all 498,836 plots that qualify as residential or residential vacant in at least one of the 2010, 2013, 2015, 2020 and 2023 CMAP inventories. Use the same eligibility rule for training, validation, test and inference. Only explicitly supervised rows in their assigned split supply targets. Broad imagery and registry tables must be joined to `inputs/plots.parquet`.
- **Paper** uses the 488,506 CMAP 2010 plots, including IDs without an assigned block group. The conversion step selects those exact IDs from a broader panel. Replay and estimation reject a changed set. The published data stay frozen until a separate edition is approved.
- **The public vacancy map** applies a separate rail screen to the five-inventory population, leaving 498,193 plots. Its composite map also needs paper plots. Never use the displayed map, a review sample or an address match as a roster.
- **Review changes** belong in the live tools. After a session, use `python model/v13.py refresh-labels` and then `python model/v13.py check`. A changed snapshot retires earlier score pointers. Reopen Studio after refreshing. Keep follow-up review cohorts separate until a new design is approved.
- **New provider exports** go into an isolated edition root. Copy the required configuration and reference files there, collect the intended sources, then use `infill --root EDITION status`. Pending attempts appear under `unselected`. Use `python -m chicago_infill.source_runs --root EDITION --select SOURCE=RUN` with one selection per source. Select all five local crime sources from one run together. Review `metadata/proposed-source-runs.json`, install it as that edition's `config/source-runs.json` and validate there. Compare coverage, row counts, hashes and IDs before adopting a new edition. A source pin alone cannot update an existing V13, paper or atlas release.
- **Publishing** requires an explicit revision. [Check the publication instructions](docs/publication.md) before packaging. Keep private evidence, machine configuration, unpublished decisions and cloud inventory files out of Git, public ZIPs and hosting stages. A successful commit, push, local build and deployment are four different events.

## Maintain the map

Use Python from the project environment at the repository root. These commands inspect files without fitting models, estimating effects, starting services or publishing anything.

| Command | Scope |
| --- | --- |
| `python scripts/workspace.py public` | Check the frozen packet and three V12 model binaries using the standard library. |
| `python scripts/workspace.py check` | Also verify local source selections, atlas inputs, current V13 file metadata and live label identity, and both packet copies. Requires the private research workspace. |
| `python scripts/workspace.py manifest` | Perform the checks and rebuild the private HTML and CSV inventory against the saved remote observations. |
| `python scripts/workspace_images.py --output metadata/workspace` | Reindex local image and tensor references after an approved imagery change. Recheck remote availability separately. |

The inventory is a dated observation. Offline refreshes leave remote verification dates unchanged. A stale or missing input stops the check. Keep the last good edition intact, investigate, and document any intentional replacement before changing a lock. See the [research workflow](docs/research-workflow.md) for promotion and release steps.

For retirement, trace code, database views, open reviewers, replication and deployed-site dependencies first. Move only superseded files, preserve their former paths and reason, then verify every destination and the surviving consumers. Keep uncertain or in-use material separate from approved inputs until its role is resolved. Never run recovery scripts through the legacy directory junctions.
