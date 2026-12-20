# Publishing the study

Work from the repository root, where `model/` and `paper/` sit side by side. Git records changes to the study, and `dist/` holds generated downloads. [Day-to-day research workflow](research-workflow.md)

## Current edition

The [V13 paper and replication](../paper/v13/) are the public analytical release. The site, individual reviews and source imagery have separate access controls. Keep the repository download limited to the files in `paper/v13/SHA256SUMS` and the checksum list itself.

```sh
python paper/v13/reproduce.py --check-only
python scripts/package_release.py paper
```

The default output is `dist/v13-replication.zip`. The [published ZIP](../paper/v13-replication.zip) contains the same files as `paper/v13/`. Before tagging a new edition, verify the PDF against the reader copy, rerun the notebook and command-line analysis using the edition's inputs, then check every archived file against its source. Keep generated results and private inputs out of the download.

## Original V12 edition

To build the original standalone paper packet, use `python scripts/package_release.py paper --edition v12`. To inspect the original tagged repository, run

```sh
python scripts/package_release.py public --ref paper-2010-2025-v12
```

The following model companion instructions apply to V12. Keep the companion files in access-controlled storage.

## Share the larger model inputs


From the author's checkout with the prepared local `data/` directory, build the separate model-input archive or one year's image index.

```sh
python scripts/package_release.py model-inputs
python scripts/package_release.py image-index --year 2023
```

`dist/v12-model-inputs.zip` contains the cohort, annual administrative features, older reviewed features, frozen encoder, and original archive locations. Readers extract it as the model's `--data-root`. For a direct Cook County download, `dist/parcel-image-index-2023.zip` provides the annual plot footprints and expected image identities. Produce another index by changing the year. [Model instructions](../model/README.md) · [Imagery sources](../model/imagery.md)

For a later edition, update the input receipts and study results, run the checks, commit and tag the revision, and supply a distinct download name with `--output dist/<edition>.zip`. [Adding an observation year](../model/updates.md)
