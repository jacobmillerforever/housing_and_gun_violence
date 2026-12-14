# Adding an observation year

The paper covers 2010–2025. Its [replication packet](../paper/README.md) freezes the V12 parcel histories, administrative extracts, geography, and outcome data together. Use a new edition to collect 2026 or a subsequent year while keeping that comparison available.

## Collect administrative records

From the repository root, use the [model environment](README.md) or a Python 3.12 environment with `PyYAML`, `requests`, and `pyarrow` installed. The first command lists the source datasets and date fields offline. The second downloads one feed. The third reads its saved receipt.

```sh
python model/admin.py plan  --year 2026 --edition first-release
python model/admin.py fetch --year 2026 --edition first-release --source universe
python model/admin.py check --year 2026 --edition first-release --source universe
```

Omit `--source` to collect or check all seven annual feeds. Each edition has its own `runs/<year>/<edition>/` directory. The downloader records the source schema, retrieval times, revision, page counts and file hashes. Run the same fetch again to resume. Use another edition label for a revised source, including a feed that previously returned zero rows. `check` reports the row count for the requested year and exits with an error for missing, partial or empty feeds. A successful extraction reflects the publisher's coverage on the collection date. Verify coverage through year end before extending the paper's follow-up period.

The check follows the downloader’s checkpoint for the exact year and source configuration. A standalone receipt from an older edition is accepted only if it is the sole receipt for that source. If multiple receipts exist without the matching checkpoint, restore the checkpoint or use a separate edition.

## Fit, score, and revise the paper

1. Add the dated Cook County ImageServer service or the corresponding shared image archive. Check coverage, year, parcel geometry, and both crop views on the sample before building the citywide inputs. [Imagery workflow](imagery.md)
2. Record the cut dates and file hashes for parcel geometries, inventories, and the updated shooting-incident source alongside the seven annual extracts. These feeds have different release schedules. Preserve the original study's parcel cohort, geographic assignments, and incident definition for a comparable extension. Document any revisions separately.
3. Prepare the longer predictor sequences and version the feature schema, model, and split. V12 was fitted on sixteen-year histories. Its encoder, decoder, training folds, and model checks use that window. A seventeenth year requires extending and validating those steps. Compare the overlapping years against the released histories because retrospective classifications and the inferred first construction year can change. [Model workflow](README.md)
4. Save the new histories, study calendar, and matched administrative inputs together. Rebuild the paper's analysis tables, estimates, and figures against that edition. Check cohort counts, the last fully observed event year, and the results quoted in the manuscript. Keep the new paper and its replication inputs under a new release name. [Paper workflow](../paper/README.md)
