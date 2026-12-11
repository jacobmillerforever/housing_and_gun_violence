# After Infill

The [After Infill homepage](https://afterinfill.com/) shows the Hamlin Avenue parcel in 2019, 2020, and 2021. Below the photographs are the study, interactive map, parcel review, and GitHub links. The After Infill masthead on each page returns to the homepage.

The atlas opens on Chicago in 2025. Selecting a block group or ward opens its aerial. Click a neighboring area on that aerial to explore it with the same year and overlay settings. The year slider changes the imagery, model labels, plot outlines and shooting locations together from 2010 through 2025. Current ward boundaries (effective May 2023) apply throughout. Historical shootings can be shown for one year or cumulatively from 2010. Each incident opens its RD number and its fatal and nonfatal gunshot victim counts.

The geographic release includes the Chicago portions of 2,313 Census block groups and all 50 wards. The paper follows 2,167 block groups and a fixed cohort of 488,506 plots. The original atlas joined the 488,506 fixed V12 histories to the 2025 five-inventory roster and added 10,314 supplemental histories, for 498,820 scored plots. CMAP classified at least half of each qualifying plot as residential or vacant residential in 2010, 2013, 2015, 2020, or 2023. The five inventories identified 498,836 candidates. The railroad screen removed 643, including 627 from the fixed cohort and 16 from the later candidates. The map displays histories for the resulting 498,193 plots. In 2025, 30,499 were vacant. During 2010–2025, 4,876 distinct plots first converted from unused vacancy to housing (4,836 were still housing in 2025). The paper’s fixed cohort had 30,058 vacant plots and 2,729 distinct converted plots. Ownership and forfeited tax certificates describe the 2025 snapshot. CMAP observations retain their inventory year. Plot histories distinguish dated parcel outlines from reference outlines.

The fixed scores come from `output/site-state-v12/parcel_histories_2010_2025.parquet`. The supplemental annual labels come from `output/vacancy-2025-five-inventories/annual_scores/`. The public [eligibility roster](../../paper/replication/data/vacancy_roster_2025.csv) records each inventory flag, the railroad exclusion, and the 2025 model state by plot ID. `build_residential_counts.py` checks these flags against every mapped ID and reproduces the paper’s conversion dates from its annual histories before aggregating the larger set.

The landing page’s **Review vacant-to-housing plots** link opens 857 mapped plots from the 858 that set treatment timing in the paper. Each review shows the parcel in the year before its conversion and the year the conversion began. Readers can move between parcel histories or choose a cohort. The map reviewer includes the 2,716 paper conversions in the residential inventory. The [replication directory](../../paper/replication/Switcher%20plots.html) documents all 2,729, with PINs, addresses, and neighborhoods. Run `python paper/build_switcher_index.py` from the repository root to regenerate both the directory and the review roster from the replication data.

## Review and publish human labels on the research computer

Double-click [Open private reviewer](Open%20private%20reviewer.cmd). It opens the same parcel reviewer with an **Edit** button under each dated image. Keep its server window open while working. The research computer’s existing Google Cloud login supplies the private imagery. A local launcher under your Windows account grants access to the label editor.

1. Choose **Edit** under either year or both. Select the land use you see in that year. Selecting the same state as the model records a human confirmation. You can add a note about the evidence.
2. Choose **Save & next parcel** to save the selected years together and advance. **Save draft** keeps the current parcel open. Reopening a parcel shows its saved human labels alongside the original model classifications.
3. Open **Publish drafts**, review the pending parcel-years, and confirm. Each publication creates a private model-data release under `data/private/reviewer-labels/releases/`. The CSV records the human label, the displayed model label, the note and the revision. The `model/` subfolder contains the cumulative human-labeled dataset, its train, validation and test assignments, and the receipt. A later correction creates a new revision.

The private database and release files stay on this computer. Back up `data/private/reviewer-labels/` with your research data while the local editor is closed. Held-out plots retain their assigned roles. The receipt counts separately any reviews excluded by the model’s existing geographic or imagery rules. Model fitting uses a release only when you select it for a new run. [Model guide](../../model/README.md)

## Start from a clean checkout

Git contains the landing page, atlas interface, styles, navigation, small display images, build and validation scripts, Firebase configuration, and source for the read-only Cloud Run service. The authored browser files live directly in `dist/`. The rendered study and its figures come from the repository's `paper/` directory. To review the home page and HTML paper locally, run the following from the repository root with Python 3.12.

```powershell
cd sites/chicago-land
python build_paper.py
python -m http.server 8776 --bind 127.0.0.1 --directory dist
```

Open `http://127.0.0.1:8776/`. The landing page's three Hamlin Avenue photos are included in Git. To regenerate them from the paper's original figures, install Pillow and run `python build_landing_photos.py`. To add slides later, put a self-contained HTML deck or PDF in `dist/slides/`, set `SLIDES_URL` in `site_navigation.py` to its website-relative path, and run `python site_navigation.py` after packaging the paper.

The complete atlas also needs the dated display release. The following PowerShell commands restore its inputs into a fresh checkout using a Google Cloud account with read access to the private release bucket. Run them from `sites/chicago-land` with the Google Cloud CLI on PATH, Python packages `Pillow` and `requests`, and Node.js. The two Python builders regenerate the compressed parcel files, local aerial previews and default-year detail tiles. Detailed original model images stay in the research archives.

```powershell
$atlasSource = "gs://chicagolotbylot-atlas-prod/releases/citywide-2010-2025-v1/citywide"
$atlasDir = "dist/citywide"
New-Item -ItemType Directory -Force "$atlasDir/evidence" | Out-Null
foreach ($layer in "geography", "areas", "plots", "footprints", "shootings") {
  gcloud storage rsync "$atlasSource/$layer" "$atlasDir/$layer" --recursive
  if ($LASTEXITCODE) { throw "Failed to restore $layer" }
}
gcloud storage cp "$atlasSource/geography-release.json" "$atlasDir/geography-release.json"
gcloud storage cp "$atlasSource/evidence/codebook.json" "$atlasDir/evidence/codebook.json"
gcloud storage rsync "$atlasSource/aerial" "$atlasDir/aerial" --recursive --exclude='(^|/)tiles[.]bin$'
python build_parcel_map.py
python build_residential_counts.py
node check_parcel_map.mjs
python build_aerial_boundaries.py
python build_area_previews.py
```

The aerial builder reads the necessary byte ranges of each archived year with the active Google Cloud login. To re-create the original source archives themselves, the research build also needs the raw Cook County archive, the project's date-specific research tables, and its historical collection environment. The author checkout has these under `data/`, `output/`, and `archive/legacy-workspace/`.

## Serving the atlas

Firebase Hosting serves the HTML paper, interface, map data, and all 2025 aerial tiles. Opening an area loads a photograph cropped to its bounds, then the center tile and its neighbors at the current zoom. The tile grid is shared across all sixteen years. Requests for detailed historical tiles read the corresponding WebP from that year's archive. The parcel inspector reads administrative evidence and the selected year's original model images through the Cloud Run service `lotbylot-evidence` in `us-central1`.

Each block group has one compressed map file containing its eligible parcels, dated footprints, model states, and shooting cases. Each ward starts with a small parcel file centered in the ward and loads its remaining parcels in batches. The year slider reuses those records. To rebuild these display files after changing the research release, run `python build_parcel_map.py`, `python build_residential_counts.py`, `node check_parcel_map.mjs`, `python build_area_previews.py`, and `python build_basemap.py --navigation` in this directory before staging. The parity check compares the new parcel files to the original release across all years.

The atlas cloud project is `chicagolotbylot`. Its private release files live under `gs://chicagolotbylot-atlas-prod/releases/citywide-2010-2025-v1/`. Imagery acquisition and resolution vary by source. The annual manifest records source coverage. The inspector links to the exact images that informed the model.

## Review a citywide release privately

Run from `sites/chicago-land` using the research Python environment. The staging command prints the fingerprint of the files selected for Firebase. The private preview uses the research account's Cloud Run credentials and listens on loopback.

```powershell
python stage_citywide.py
python preview_citywide.py --release
```

Open `http://127.0.0.1:8776/atlas.html?ward=21`, `/atlas.html?group=170314207003&year=2010` or `/paper/`. Parcel inspection and historical detail tiles also require the preview account to have the Cloud Run Invoker role on `lotbylot-evidence`. To prepare an unpublished Firebase version on Windows, run `python stage_private_hosting.py --stage --sha256 DIGEST` with the digest from the staging command. The uploader verifies every file against the finalized version.

The preview authenticates to Cloud Run on this computer. At public launch, enable visitor access to the read-only Cloud Run service, release the verified Hosting version and check a detailed aerial and an original parcel photo through the custom domain in a signed-out browser. The storage bucket and research archives can stay private. [Firebase Hosting and Cloud Run](https://firebase.google.com/docs/hosting/cloud-run)

## Rebuild the pilot

From the study repository root, use the existing research Python environment. The imagery exporter needs the dated footprint tables, released image indexes, and locally available Cook County source tiles. The shooting exporter matches the study’s victim roster to the September 10, 2026 Chicago Police Department victim export in `data/raw/shooting_homicide_victims`.

```powershell
.\.venv\Scripts\python sites/chicago-land/build_pilot.py
.\.venv\Scripts\python sites/chicago-land/build_pilot_shootings.py
.\.venv\Scripts\python sites/chicago-land/build_pilot_media.py
.\.venv\Scripts\python sites/chicago-land/build_pilot_plot_years.py
.\.venv\Scripts\python sites/chicago-land/build_evidence.py
.\.venv\Scripts\python sites/chicago-land/build_paper.py
.\.venv\Scripts\python sites/chicago-land/stage_pilot.py --check-only
```

`build_geo.py` and `build_basemap.py` regenerate the city context when the release inputs change. The staging command includes the block-group and ward aggregate layers. Use `stage_pilot.py --destination tmp/chicago-pilot-publish` to assemble an update in the isolated cloud checkout and verify its file inventory and content hash. For a fresh checkout, first open the existing private Site source to retain the published history.

The source host accepts up to 64 MiB per Git push. The deployment archive has a 256 MiB limit after expansion, including tar headers and padding. Large imagery releases can stage unreferenced tile files in batches before deploying the complete validated archive. Visitors fetch the selected year’s overview and, as they zoom, detail tiles for the visible area. Ward detail tiles retain the current ward and the full inspection windows around its eligible parcels.

To rebuild Ward 27, run these Python scripts in `sites/chicago-land/` after preparing the city geography layers. `build_ward_evidence_shootings.py` assigns the study’s cases and victim counts. `build_ward_plots.py` uses those counts and the city plot roster to export annual footprints and labels. `build_ward_evidence.py` writes the compressed parcel record shards. `build_ward_evidence_models.py --fetch-archives` checks the released model crops against the original checksums. After restoring the ward imagery, run `build_ward_evidence_aerials.py --select --build` to generate the detailed local tile grid. Run `stage_pilot.py --check-only` on the assembled release.

## Review a plot

The URL retains the group, plot ID, and selected year. For example, `?group=170314207003&plot=plot_f4367580b9d48c1ac116&year=2024` opens the year before housing appeared at 6538 S Rhodes Avenue. The layer toggles control shading. The address and parcel-number search includes every eligible plot, including plots with coincident outlines.

## Ward imagery

Use the research Python environment with Rasterio installed. Run these scripts from the repository root. The archive step uses the existing read access to the study’s Google Drive and Cloud Storage archives.

```powershell
.\.venv\Scripts\python sites/chicago-land/build_ward_aerial_archive.py
.\.venv\Scripts\python sites/chicago-land/build_ward_evidence_aerials.py --select --build
.\.venv\Scripts\python sites/chicago-land/build_ward_aerials.py
```

The first command checks each needed county tile against the local cache or its archive receipt. It reads selected ZIP byte ranges from Drive and generation-pinned objects from Cloud Storage, then saves 2-foot-per-pixel derivatives under `tmp/atlas-ward27/source-thumbnails`. The GCS index is discovered automatically. Pass `--refresh-cloud-index` to refresh it. The second command builds detailed parcel tiles and any supplementary county-photo coverage from the model’s dated context images.

The last command builds a 720-pixel preview and a 2,400-pixel image in one fixed Web Mercator frame around the current ward. The study’s Cook County imagery takes precedence wherever available. In 2013, 2016 and 2018, the Illinois State Geological Survey’s county orthophoto service fills the remaining frame. In 2010–2012, 2014, 2015, 2017, 2019, 2021, 2023 and 2025, the fill comes from that year’s USDA NAIP flight. In 2020, 2022 and 2024, clear, same-year Sentinel-2 observations supply 10-metre imagery in the gaps. The annual records in `dist/ward27/media/aerial-years.json` include the contributing sources, acquisition dates where known, inside-ward coverage fractions, geographic bounds and output checksums.

## Citywide imagery

Every ward and block group uses the same dated Chicago raster. Block-group previews keep neighboring historical years in a single image and crop the selected year in the browser. Wards have individual annual previews. Visible 512-pixel tiles span zooms 10 through 16. The finest grid samples about 0.89 ground metres per pixel in Chicago. The browser can fetch individual images at `citywide/aerial/{year}/{z}/{x}/{y}.webp`. The inspector can also show the original model image with its acquisition source.

The annual sources are Cook County orthophotos archived by the Illinois State Geological Survey for 2010–2016 and 2018, and USDA NAIP flights for 2017, 2019, 2021, 2023 and 2025. In 2020, 2022 and 2024, the build restores verified Cook County photographs and fills missing areas with cloud-screened, 10-metre Sentinel-2 imagery from the same calendar year. DuPage County photographs fill western O’Hare in 2010 and 2013. Same-year USDA flights fill it in 2011, 2012, 2014 and 2015. Zooming into the airport loads the photo tiles that intersect the visible area. The site’s annual manifest records coverage, attribution and capture dates where available.

```powershell
.\.venv\Scripts\python sites/chicago-land/build_city_aerial_archive.py --years 2020 2022 2024
.\.venv\Scripts\python sites/chicago-land/build_city_aerials.py --years 2020 2022 2024 --workers 3 --stage
.\.venv\Scripts\python sites/chicago-land/fill_city_satellite_gaps.py --year 2020 --stage
.\.venv\Scripts\python sites/chicago-land/build_city_aerials.py --years 2010 2011 2012 2013 2014 2015 2016 2017 2018 2019 2021 2023 2025 --workers 3 --stage
.\.venv\Scripts\python sites/chicago-land/verify_city_aerials.py --available
.\.venv\Scripts\python sites/chicago-land/check_city_aerial_alignment.py --years 2010 2011 2012 2013 2014 2015 2016 2018 2020 2022 2024
.\.venv\Scripts\python sites/chicago-land/check_city_usda_alignment.py --years 2017 2019 2021 2023 2025
.\.venv\Scripts\python sites/chicago-land/verify_city_aerials.py --available --fill-edges
.\.venv\Scripts\python sites/chicago-land/build_city_airport_tiles.py --stage
.\.venv\Scripts\python sites/chicago-land/verify_city_aerials.py --available
```

The public-source years can also run independently in bounded cloud jobs. `--stage` writes completed display files to the private release, verifies each upload and reclaims local raster scratch space. The verification command checks the full index against the Chicago boundary at every zoom, reads individual image ranges across nine parts of the city, verifies the physical image sources, and writes the small website manifest. The alignment checks compare county photos to the study’s original rasters and USDA photos to the original USDA pixels in their native coordinate system. The map applies the measured subpixel registration adjustments recorded in the manifest. Exact model inputs and the original research archives stay in their own stores.
