# Restoring the parcel viewer under a new folder

Use this reader with a verified copy of the existing research workspace. Keep the same relative paths under a short Windows root. Verify the restored files against the backup inventory, including consistent SQLite snapshots and the review receipts. The viewer still checks the V13 pointer, source lock and live decisions. A source checkout alone does not contain this private data.

## What changes

The readers use read-only DuckDB connections and temporary views. Each connection discards its views on close. The catalog bytes, source receipts, raw provenance strings and stored paths remain unchanged.

- V13 selects six feeds from the verified manifest under `data/site-state/v13/inputs/records/`. The edition contains 246 listed files including geographic supplements. Unlisted files are ignored. The permit index and search table stay local to the edition.
- The physical assessor database already stores the site-year and PIN tables. Its four supporting views use the matching files under `inputs/assessor/` and `inputs/reference_footprints.parquet`, checked against the embedded release hashes.
- The separate annual reviewer recognizes the original catalog at `data/interim/research/plot_year_review_v1/catalog.duckdb`. After relocation it uses the original view file lists under the restored root and updates the root in memory. Restore all 286 referenced files at their original relative locations. These include the eight administrative feeds, the land bank transactions and the 16 annual files under `output/residential-plots-v1/manifests/`. V13 does not use this catalog.

Missing listed files stop the affected read, even if the old folder is still accessible. Avoid junctions, symbolic links and wildcard characters in restored paths. Other consumers that directly attach the DuckDB files, including atlas builders and one-time import scripts, still see stored paths. Do not rebuild an edition to change those paths. Uncached images still require access to their pinned cloud archives.

## Validate before use

From the restored root in the project environment, verify the release with `python model/v13.py check`. Run `python -m pytest -q tests/test_portable_catalog.py` to exercise the bindings on synthetic files. The fixtures leave old records readable, check the restored values, and verify that a missing supplement stops the read. Neither command starts a review, fits a model or publishes anything.
