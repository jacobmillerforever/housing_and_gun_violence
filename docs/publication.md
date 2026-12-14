# Publishing the study

Work from the repository root, where `model/` and `paper/` sit side by side. Git records changes to the study, and `dist/` holds generated downloads. [Day-to-day research workflow](research-workflow.md)

## Identify the publication

The [public repository](https://github.com/jacobmillerforever/housing_and_gun_violence) already has an origin. Check the [project manifest](../MANIFEST.md). On the research computer, compare the intended revision with the snapshot recorded in `metadata/workspace/index.html`. The original paper tag and subsequent updates on main are distinct revisions. Use the recorded commit behind the packet you intend to distribute.

The GitHub repository, local submission ZIP, source download, Firebase Hosting release and Cloud Run service have separate publication histories. Building a ZIP affects only local files. Before publishing, inspect its file list and compare the packet hashes. Keep private review data and inventories out of the public bundle.

## Publish a paper edition

Link your website to the PDF at `paper/replication/Paper.pdf` or host the browser edition starting at `paper/paper.html`, retaining the relative paths under `paper/`. To inspect the original tag without replacing the current download, give it its own output path.

```sh
python scripts/package_release.py public --ref paper-2010-2025-v12 --output runs/original-tag/public.zip
```

The default output is `dist/chicago-construction-2010-2025.zip`. The builder reads the specified Git revision and verifies its frozen paper inputs. A run without `--ref` uses the last commit on the current branch. A new tracked module or exhibit enters the next release with its commit. The archive's generated file inventory allows an extracted download to be repacked without Git.

On GitHub, create a release from the edition tag and attach the public ZIP if you want a downloadable replication packet. Keep the model-input companion in access-controlled storage when sharing the original cloud locations or Drive file index with selected readers. GitHub's regular Git file limit is 100 MiB. [Creating releases](https://docs.github.com/en/repositories/releasing-projects-on-github/managing-releases-in-a-repository) · [Large files on GitHub](https://docs.github.com/en/repositories/working-with-files/managing-large-files/about-large-files-on-github)

## Share the larger model inputs

From the author's checkout with the prepared local `data/` directory, build the separate model-input archive or one year's image index.

```sh
python scripts/package_release.py model-inputs
python scripts/package_release.py image-index --year 2023
```

`dist/v12-model-inputs.zip` contains the cohort, annual administrative features, older reviewed features, frozen encoder, and original archive locations. Readers extract it as the model's `--data-root`. For a direct Cook County download, `dist/parcel-image-index-2023.zip` provides the annual plot footprints and expected image identities. Produce another index by changing the year. [Model instructions](../model/README.md) · [Imagery sources](../model/imagery.md)

For a later edition, update the input receipts and study results, run the checks, commit and tag the revision, and supply a distinct download name with `--output dist/<edition>.zip`. [Adding an observation year](../model/updates.md)
