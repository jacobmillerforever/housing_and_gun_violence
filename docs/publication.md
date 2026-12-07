# Publishing the study

Work from the repository root, where `model/` and `paper/` sit side by side. Git records changes to the study, and `dist/` holds generated downloads. [Day-to-day research workflow](research-workflow.md)

## First push to GitHub

1. Create an empty repository in the GitHub account or organization that should own it. Choose its visibility and leave the README, license, and .gitignore options unchecked. [Create a repository](https://github.com/new)
2. Copy the HTTPS or SSH URL from the new repository. In PowerShell at the study root, substitute that URL below. Git may open a sign-in prompt.
3. Push the tagged paper edition when you want the reader to have a permanent link to that version.

```sh
git remote add origin https://github.com/YOUR-ACCOUNT/YOUR-REPOSITORY.git
git remote -v
git push -u origin main
git push origin paper-2010-2025-v12
```

Use `git remote add` once. After that, push later commits with `git push`. Branches under `explore/` stay local until you choose to push them. [GitHub's guide to publishing existing code](https://docs.github.com/en/migrations/importing-source-code/using-the-command-line-to-import-source-code/adding-locally-hosted-code-to-github)

## Publish a paper edition

Link your website to the PDF at `paper/replication/Paper.pdf` or host the browser edition starting at `paper/paper.html`, retaining the relative paths under `paper/`. To provide a download, build the tagged edition from the repository root.

```sh
python scripts/package_release.py public --ref paper-2010-2025-v12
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
