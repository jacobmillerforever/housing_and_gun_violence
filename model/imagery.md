# Reproduce the aerial inputs

V12 classifies a **plot in a year**. It uses a close view of the plot, a wider view of its surroundings, and the footprint masks available in the original release. Both views are 384 × 384 pixels. The released image index records which views and masks exist. During a historical rebuild, the reader checks each image and mask against that index.

## Try one plot

From the repository root, use Python 3.12 in a virtual environment. This example needs two county tiles for one 2023 plot. It runs without a Google account. The two Parquet files in `model/example` supply the footprint, crop bounds and original checksums.

```sh
python -m pip install numpy pandas pyarrow Pillow requests shapely pyproj
python model/imagery.py --source county --release model/example --year 2023 --output runs/imagery-example
```

The command saves the original tiles in `runs/imagery-example/tiles/2023/` and the verified close image, wide image and wide mask in `runs/imagery-example/year_2023.sqlite3`. The release has no separate close mask for this plot. To see the image records or inspect one JPEG, run the following from the repository root.

```python
import io
import sqlite3
from PIL import Image

with sqlite3.connect("runs/imagery-example/year_2023.sqlite3") as db:
    print(db.execute("SELECT plot_id, close_image, wide_image FROM plots").fetchall())
    image, = db.execute("SELECT content FROM blobs JOIN plots ON sha256 = wide_image").fetchone()
Image.open(io.BytesIO(image)).show()
```

## Choose the source of the pixels

Extract the owner's optional `v12-model-inputs.zip` into `model-data/`. Its `imagery/manifest.json` identifies the archived tables, and `imagery/source_tiles.parquet` indexes the original Drive files. The archive also provides `encoder.pt` and `archive-inputs.json` at its root. To obtain the image indexes and footprint tables, fetch the manifest's assets as shown under **From crops to classifier inputs**, or obtain the two folders directly from the owner. Their relative paths are `images/year_YYYY.parquet` and `geometry/year_YYYY.parquet`; bounds use Illinois State Plane East feet (EPSG:3435). Below, `runs/tables` contains the restored folders. The original research workspace can pass `data/interim/research/cmap_training_sample_v1` directly. Use the [model dependencies](requirements.txt) for the full workflow.

Readers downloading directly from Cook County can also extract the owner's `parcel-image-index-YYYY.zip` files into `runs/tables`. These contain the original annual footprints and image checksums for use with the commands below. [Package annual crop indexes](../docs/publication.md)

| Source | What to obtain from the data owner | What gets downloaded |
| --- | --- | --- |
| Google Cloud Storage | The annual image index and permission to read its crop archives or a mirror | The indexed model JPEGs and available masks. The reader checks individual member hashes and pins each archive read to its object generation. |
| Google Drive | Viewer access to the archive files, the accompanying `source_tiles.parquet` index, annual geometry and image indexes | Original county tiles stored as members of the owner's batch ZIPs. The command reads the required byte ranges and renders the two views from each plot's footprint. |
| Cook County | Annual geometry and image indexes for the historical study | Original imagery from `CookOrthoYYYY/ImageServer/exportImage` for each required tile. The same crop and mask code renders the views. |
| Local files | Original tiles extracted to `YEAR/X_Y.jpg`, annual geometry and image indexes | The command reads the files directly. A mounted shared drive works with this layout. |

Run one of the following. Use your own output directory and replace the example bucket or index path as needed. Add `--plot PLOT_ID` for a smaller run. Supply multiple years after `--year` to restore a longer series.

```sh
python model/imagery.py --source gcs --release runs/tables --year 2023 --output runs/crops
python model/imagery.py --source gcs --gcs-mirror gs://YOUR-BUCKET/crops --release runs/tables --year 2023 --output runs/crops
python model/imagery.py --source drive --drive-index model-data/imagery/source_tiles.parquet --county-fallback --release runs/tables --year 2023 --output runs/crops
python model/imagery.py --source county --release runs/tables --year 2023 --output runs/crops
python model/imagery.py --source tiles --tile-root shared/source/tiles --release runs/tables --year 2023 --output runs/crops
```

GCS reads use application default credentials for an account with bucket object read access. In a mirror, keep each archive's original object path under the supplied prefix. Member hashes still come from the published index. [Google Cloud ADC setup](https://cloud.google.com/docs/authentication/provide-credentials-adc)

Drive reads use application default credentials with the `https://www.googleapis.com/auth/drive.readonly` scope. One setup uses a service account with ADC and a shared folder granting that account Viewer access. For interactive local ADC with Drive access, use a Desktop OAuth client and sign in as a viewer of the shared folder. The owner's existing Windows Credential Manager connection also works with `--drive-auth windows` and the optional `config/google_drive_requirements.txt` dependencies. Keep credentials outside the shared release. [Local ADC setup with Google Drive scopes](https://cloud.google.com/docs/authentication/set-up-adc-local-dev-environment)

The Drive index maps each original tile key to its ZIP member and Drive file ID. It works when the owner shares the existing files. Copying them to a different Drive creates new IDs and requires a revised index. With `--county-fallback`, the county supplies tiles outside the Drive collection. Access failures on indexed archives are reported. The original workspace index is `data/interim/research/cmap_training_sample_v1/images/source_tiles.parquet`.

Each annual SQLite file contains a `plots` row for every processed plot and a `blobs` row per distinct SHA-256. An interrupted command can reuse finished plots and tiles. Missing views retain null hashes. A mismatch with the historical index stops processing at the affected plot. Use a separate release and output directory for revised source data.

## From crops to classifier inputs

For the full rebuild, obtain the **temporal release manifest and tables**, the **frozen temporal encoder checkpoint**, and the **V12 companion tables**. The first manifest in the original workspace is `data/interim/research/cmap_training_sample_v1/cloud_release/manifest.json`. It lists annual predictors, geometry and image indexes, metadata, reference targets and labels. A reader with access to the original table bucket can fetch its assets with the first command below. An owner can also distribute the same tables in the manifest's relative layout and include `manifest.json` in that directory.

```sh
python scripts/run_cmap_temporal.py fetch --manifest model-data/imagery/manifest.json --output runs/tables
python scripts/run_cmap_temporal.py prepare --data runs/tables --manifest runs/tables/manifest.json --config model/temporal_config.json --checkpoint model-data/encoder.pt --output runs/temporal-panel
```

Restore **all years 2010 through 2025** and all indexed plots to one `runs/crops` directory, using the chosen source. For example, with the archived model crops:

```sh
python model/imagery.py --source gcs --release runs/tables --year 2010 2011 2012 2013 2014 2015 2016 2017 2018 2019 2020 2021 2022 2023 2024 2025 --output runs/crops
python model/tensors.py --panel runs/temporal-panel --images runs/crops --checkpoint model-data/encoder.pt --checkpoint-sha256 0c9e21af861803e10768147e84e602dcc1377d2a96fecb3f29f721903c261129 --output runs/rebuilt-tensors
python model/reproduce.py score --data-root model-data --manifest runs/rebuilt-tensors/full_inputs.json --output runs/rebuilt-scores
```

`model/tensors.py` joins the plots' annual administrative records with frozen image features and saves 128 numbered NumPy shards. Its manifest records the rebuilt file hashes, the preprocessing identity, the compute device and the checkpoint. Use `--part 0` for a first shard and repeat without the filter to resume. Device or library differences can affect numeric feature values. Keep the archived tensors for exact release comparisons. The local store, image features, and tensors are citywide datasets; the one-plot example above exercises acquisition on ordinary laptop storage.

The upstream image index covers the city's 488,506 scoring plots and all 272 later review plots whose features the V12 training worker extracts from these tensors. For the earlier 1,259 plots in the labeled V12 roster, training reads the companion `legacy_features.parquet` snapshot. These legacy features, the human labels, splits and administrative tables are separate inputs to model replication. [V12 model workflow](README.md)

## Collect a new imagery year

When the new county service and parcel snapshot are available, first reconcile the new PINs to stable research plot IDs and combine all member parcels within each plot. Supply that dated layer as GeoParquet with one string `plot_id` per plot and a declared CRS. Retain rows with missing geometry where a whole footprint cannot be established. For WKB Parquet without CRS metadata, add `--crs EPSG:3435` (or the source's actual CRS) and, if needed, `--geometry COLUMN`.

```sh
python model/boundaries.py --input shared/plot-boundaries-2026.parquet --year 2026 --release shared/imagery-2026
python model/imagery.py --source county --release shared/imagery-2026 --year 2026 --new-vintage --output runs/2026/first-release/crops
```

The first command writes `geometry/year_2026.parquet` with the projected plot footprint, geometry hash, observation year and both crop bounds. The second writes the year's image hashes from the available source tiles. A row without geometry retains missing imagery. An unusable required tile or unavailable county service raises an error. Record and review source coverage before releasing the new year. V12's released scoring protocol uses the original sixteen years. Extending the classifier and the empirical follow-up requires the additional work in the [annual update guide](updates.md).
