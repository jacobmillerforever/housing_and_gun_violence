"""Check edition boundaries and rebuild the private workspace map without network access."""
import argparse
from collections import Counter
import csv
from datetime import datetime
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import quote
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "metadata/workspace"
HOME = Path("data/site-state/v13")
HISTORY = "archive/project-history"
SITE = "sites/chicago-land"
sys.path[:0] = [str(ROOT / "src"), str(ROOT / SITE)]


def read(path):
    return json.loads((ROOT / path).read_bytes())


def digest(path):
    with (ROOT / path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def git(*args):
    return subprocess.check_output(["git", "-c", "core.safecrlf=false", "--no-optional-locks", *args], cwd=ROOT).decode("utf-8")


def local(path):
    return "../../" + quote(str(path).replace("\\", "/"))


def write_csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def check_packet():
    packet = read("paper/release.json")["files"]
    root = ROOT / "paper/replication"
    require({p.relative_to(root).as_posix() for p in root.rglob("*")
             if p.is_file() and "__pycache__" not in p.parts and p.name != ".gitattributes"} == set(packet),
            "Files added to or missing from the frozen packet")
    for name, sha in packet.items():
        require(digest(root / name) == sha, f"Changed paper file {name}")
    lock = read("model/release/MODEL_LOCKED.json")
    score = read("model/release/SCORES_VERIFIED.json")
    require(lock["version"] == score["version"] == "V12" and score["plots"] == 488506, "Wrong paper edition")
    for key, name in lock["files"].items():
        require(digest("model/release/" + name) == lock["sha256"][key], f"Changed V12 model file {name}")
    print(f"Verified {len(packet)} paper files and {len(lock['files'])} V12 model binaries.")
    return packet


def check_local(packet, commit):
    import atlas_inputs
    from chicago_infill.source_runs import active_runs
    from v13_data import current_release

    current_release(ROOT)
    release = read(HOME / "manifest.json")
    selected, crime = active_runs(ROOT)
    for file in (crime or {}).get("derivatives", []):
        path = ROOT / file["path"]
        require(path.stat().st_size == file["bytes"], f"Changed crime file {path}")
    groups = [*atlas_inputs.inventory(), "tabular"]
    for group in groups:
        atlas_inputs.files(group)
    require(digest(atlas_inputs.file("histories")) == read("model/release/SCORES_VERIFIED.json")["histories_sha256"],
            "Atlas histories differ from the V12 score receipt")
    for path, prefix in (("output/Chicago housing replication.zip", "Chicago housing replication/"),
                         ("dist/chicago-construction-2010-2025.zip", "paper/replication/")):
        with ZipFile(ROOT / path) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
            require(len(names) == len(set(names)), f"Repeated entries in {path}")
            members = {n[len(prefix):] for n in names if n.startswith(prefix)}
            if path.startswith("dist"):
                members.discard(".gitattributes")
            require(members == set(packet), f"Wrong contents in {path}")
            if path.startswith("dist"):
                inventory = z.read("config/publication-files.txt").decode().splitlines()
                require(inventory[0] == f"# Source commit {commit}" and set(inventory[1:]) == set(names),
                        "Public ZIP and GitHub snapshot differ")
            else:
                require(len(names) == len(packet), "Unexpected submission files")
            for name, sha in packet.items():
                with z.open(prefix + name) as stream:
                    require(hashlib.file_digest(stream, "sha256").hexdigest() == sha, f"Stale {path} / {name}")
    print(f"Verified V13 pointer and live label identity, {len(selected)} source receipts, "
          f"{len(groups)} atlas groups and both paper ZIPs.")
    return release


def git_rows(remote, rows):
    def tree(ref):
        result = {}
        for line in git("ls-tree", "-rz", ref).split("\0"):
            if line:
                info, name = line.split("\t", 1)
                result[name] = info
        return result

    base = remote["heads"]["main"]
    repo = remote["url"]
    main = tree(base)
    changed = set(git("diff", "--name-only", "-z", "--no-renames", base, "--").split("\0"))
    others = set(git("ls-files", "-z", "--others", "--exclude-standard").split("\0"))
    # A path can be unpublished on main while already saved on a research branch.
    saved = {}
    for branch, ref in sorted(remote["heads"].items()):
        if branch == "main":
            continue
        different = set(git("diff", "--name-only", "-z", "--no-renames", ref, "--").split("\0"))
        for name in (tree(ref).keys() & changed) - different:
            saved.setdefault(name, (branch, ref))
    counts = Counter()
    for name in sorted((set(main) | changed | others) - {""}):
        if name in saved:
            state = "Saved on branch"
        elif name not in main:
            state = "Local only"
        elif not (ROOT / name).is_file():
            state = "Absent locally"
        elif name in changed:
            state = "Local edits"
        else:
            state = "Matches main"
        counts[state] += 1
        desc = {
            "model": "Paper model and viewer",
            "src": "Shared research and review code",
            "sites": "Atlas source or maintained web file",
            "paper": "Paper, figures and replication",
            "scripts": "Research and packaging tools",
            "config": "Configuration and source selection",
            "tests": "Regression checks",
        }.get(name.split("/")[0], "Project file")
        if name.startswith("paper/replication/"):
            desc = "Frozen replication packet"
        if name == "model/viewer.py":
            desc = "Parcel History Studio launcher. Compare its local status with the recorded GitHub revision."
        if name == "src/chicago_infill/parcel_history_studio.py":
            desc = "Shared viewer and historical models. Current data come from v13_history_studio.py."
        if name.startswith(("scripts/v13", "model/v13", "src/chicago_infill/v13")):
            desc = "Current V13 reader, viewer or source lock"
        if "switcher" in name and not name.startswith("paper/"):
            desc = "Switcher review workflow or supporting files"
        if name in ("scripts/prepare_v13_model_data.py", "scripts/prepare_v13_switcher_review.py"):
            desc = "Historical comparison only. Use model/v13.py for current data."
        url = f"{repo}/blob/{base}/{quote(name)}" if name in main else local(name)
        group = "GitHub main" if name in main else "Working tree"
        if name in saved:
            branch, ref = saved[name]
            desc += f". Matches {branch} at {ref[:12]}. " + ("Different on main." if name in main else "Absent on main.")
            url = f"{repo}/blob/{ref}/{quote(name)}"
            group = "Research branch"
        rows.append(dict(group=group, location=name,
                         status=state, description=desc, url=url))
    refs = {k: v for k, v in remote["heads"].items() if k != "main"}
    refs.update({name: tag["commit"] for name, tag in remote["tags"].items()})
    for label, ref in refs.items():
        other = tree(ref)
        rows.append(dict(group="GitHub history", location=label, status="Separate revision",
                         description=f"{len(other)} files at {ref}. Only differences from main listed below.",
                         url=f"{repo}/tree/{ref}"))
        for name in sorted(main.keys() | other.keys()):
            if main.get(name) == other.get(name):
                continue
            status = "Missing here" if name not in other else "Different here" if name in main else "Only on this ref"
            rows.append(dict(group="GitHub history", location=f"{label} / {name}", status=status,
                             description=f"Compared with main at {base[:12]}.",
                             url=f"{repo}/blob/{ref}/{quote(name)}" if name in other else ""))
    return len(main), counts


def drive_inventory(remote):
    import duckdb
    with duckdb.connect() as db:
        tiles = dict(db.execute("SELECT drive_id, count(*) FROM read_parquet(?) GROUP BY drive_id",
                                [str(ROOT / HOME / "images/source_tiles.parquet")]).fetchall())
    uploads = read("metadata/checkpoints/parcel_drive.json")["uploads"]
    files = {f["id"]: f for f in remote["files"]}
    require(not remote["more"] and len(files) == len(remote["files"]), "Incomplete Drive snapshot")
    result = []
    for record in sorted(uploads.values(), key=lambda item: item["name"]):
        f = files[record["id"]]
        require(f["name"] == record["name"] and int(f["size"]) == int(record["size"])
                and f["md5Checksum"] == record["md5"], f"Drive receipt mismatch at {f['name']}")
        result.append(dict(name=f["name"], id=f["id"], bytes=f["size"], md5=f["md5Checksum"],
                           receipt_sha256=record["sha256"], indexed_tiles=tiles.get(f["id"], 0),
                           url="https://drive.google.com/open?id=" + f["id"]))
    require(len({r["id"] for r in result}) == len(result) and tiles.keys() <= {r["id"] for r in result},
            "Missing or duplicated Drive ID")
    return result

def locations(release, cloud, drive, uploads, remote, rows):
    guides = []
    def add(group, path, state, detail, title="", url=None):
        path = str(path)
        if url is None:
            require((ROOT / path).exists(), f"Missing mapped path {path}")
            url = local(path)
        rows.append(dict(group=group, location=path, status=state, description=detail, url=url))
        if title:
            guides.append(dict(group=group, title=title, location=path, detail=detail, status=state, url=url))

    commit = remote["heads"]["main"]
    repo = remote["url"]
    pop, labels = release["population"], release["labels"]
    add("GitHub", "main @ " + commit[:12], "Public snapshot",
        f"Snapshot of main checked on {remote['checked_local_date']}. Check Saved on branch, Local edits and Local only before switching machines.",
        "What the recorded GitHub revision contains", f"{repo}/tree/{commit}")
    add("Local research", "model/viewer.py", "V13", "Start with python model/viewer.py --open. The local launcher uses the V13 manifest selected by data/site-state/CURRENT.json.",
        "Current Parcel History Studio")
    add("Local research", "data/site-state/CURRENT.json", "V13",
        f"{pop['plots']:,} qualifying plots across 2010, 2013, 2015, 2020 and 2023. The paper retains {pop['paper_plots']:,} CMAP 2010 IDs.",
        "Which plots qualify")
    add("Local research", "data/site-state/v13/inputs", "V13",
        "Use catalog.duckdb with records/ for addresses, assessor values, characteristics and permits. physical_assessor.duckdb matches sites. Search by PIN or plot ID when an address is absent.",
        "Administrative records for the viewer")
    add("Local research", "data/site-state/v13/labels/labels.parquet", "Snapshot",
        f"{labels['rows']:,} human decisions at snapshot time, including held rows. Use supervised and tabular_split. Refresh after editing.",
        "Consolidated labels")
    add("Live review", "data/annotations/switcher_set_aside_annual_cards_v1", "Private",
        "The open review writes to decisions.sqlite3. Preserve the queue and split design. Take transactionally consistent backups while labeling.",
        "Where the annual cards save")
    add("Replication", "paper/replication", "Frozen V12",
        "Use Paper.pdf, the notebook, Start here.html and data/ together. The paper release lists the expected hashes. The older Git tag has a separate inventory.",
        "Published paper and input data")
    folder = "https://drive.google.com/drive/folders/" + drive["folder"]
    indexed = sum(bool(r["indexed_tiles"]) for r in uploads)
    add("Google Drive", "chicago_parcel_images", "Remote snapshot",
        f"{len(uploads):,} upload receipts matched by ID, size and MD5 on {drive['verified'][:10]} UTC. {indexed:,} supply indexed source tiles. See drive.csv.",
        "Original aerial tiles", folder)
    crops = cloud["v13_crop_archives"]
    add("Cloud Storage", "metadata/workspace/cloud-archives.csv", "Private index",
        f"{crops['matching_generations']:,} of {crops['local_references']:,} ZIP generations matched at the cloud check. Use images/committed_YYYY.parquet for individual close and wide members. Bytes load on demand.",
        "Processed parcel images")
    add("Cloud Storage", "metadata/workspace/cloud-inputs.csv", "Private index",
        "Cloud addresses, generation IDs and SHA-256 for encoder, tensor shards and original training inputs. Preserve long generation IDs as text.",
        "Model files in Google Cloud")
    atlas, research = cloud["projects"]
    hosting = atlas["firebase_hosting"]["sites"][0]
    deploy = hosting["latest"]
    add("Firebase Hosting", "afterinfill.com", "Deployed snapshot",
        f"{atlas['project']} • {deploy['releaseTime'][:10]} UTC • {int(deploy['version']['fileCount']):,} files. Separate from the local preview and private label editor.",
        "Public atlas", hosting["custom_domains"]["domains"][0]["url"])
    add("Archive", "archive/README.md", "History only",
        "Past methods, retired labels, old outputs and earlier downloads. Search by former name. Legacy junctions lead to live data. Never run a builder there.",
        "Where retired work went")
    add("Archive", HISTORY + "/tmp", "Backup needed",
        "Five historical pilot bundles matched local receipts. Their recorded cloud generations returned 404. Keep an independent copy.",
        "Historical pilots at risk")

    for path, detail in {
        "MANIFEST.md": "Guide to the full workspace and change process.",
        "data": "Private study data, acquisition inputs, annotation databases and machine state.",
        "output": "Retained paper, map, evidence and other local results. See output/README.md.",
        "tmp": "Local workspaces, runtime tools and disposable material. Some contain independent Git checkouts.",
        "metadata": "Retrieval receipts, checks, inventory and machine state.",
        "upstream": "Separate research code, external projects, validation work and patches.",
        "archive": "Historical reference only. Do not follow junctions.",
        "dist": "Local publication downloads. Distinct from sites/chicago-land/dist.",
        "archive/project-history/moves.csv": "Journal of prior paths, destinations and reasons.",
        "archive/retired-site-state/original-paths.csv": "Prior site-state move journal.",
        "archive/migration/moved-paths.txt": "Earlier migration list.",
        "archive/legacy-workspace/parcel_labels.csv": "Retired parcel labels.",
        "archive/legacy-workspace/parcel_labels_2023.csv": "Retired 2023 labels.",
        "data/site-state/v13/inputs/records": "Local source of viewer evidence, addresses, values, characteristics, universe and permits.",
        "data/site-state/v13/inputs/catalog.duckdb": "Administrative views and permit links for the current viewer. The views use absolute file paths.",
        "data/interim/research/plot_year_review_v1": "Earlier catalog used by the atlas, open review and source importer only. Its roster is superseded.",
        "data/interim/research/site_state_v13": "Earlier comparison design and reviewed vectors. Inherited labels are incomplete.",
        "data/interim/research/homework_v10_full": "Pinned original tabular features for the frozen paper and V13 preparation.",
        "data/interim/research/homework_cmap2010_v1": "Original fixed CMAP 2010 cohort. Required by the paper companion and V13 checks.",
        "data/interim/research/site_state_v7_full_panel_v1": "Original tensor archive references. Never a source of current predictions.",
        "data/interim/research/site_state_reversal_v10": "Pinned legacy features for V12 companion packaging.",
        "data/interim/research/cmap_training_sample_v1": "Original parcel geometry, image and CMAP manifests for source imports.",
        "data/interim/research/physical_site_assessor_v1": "Original assessor match and source links for the physical site.",
        "data/interim/research/crime": "Local public-safety derivatives selected through config/source-runs.json.",
        "data/interim/research/v10_five_year_housing": "Prior work retained in place because of a Windows junction. Never select for current work.",
        "tmp/atlas-cartography": "Local cartographic assets for the atlas.",
        "tmp/atlas-citywide-evidence": "Local build of parcel evidence and private model indexes.",
        "tmp/atlas-citywide-geography": "Citywide atlas geography and building inputs.",
        "tmp/atlas-ward27": "Ward-level aerial and map build support.",
        "tmp/firebase-hosting-stage": "Local hosting build stage only.",
        "tmp/paper-preview": "Paper preview files.",
        "data/site-state/v13/manifest.json": "File identities, label digest, review status and roster counts.",
        "data/site-state/v13/images/cache": "Verified cached crops only. Partial and replaceable from the pinned archives.",
        "data/private/reviewer-labels/review.sqlite3": "Local atlas drafts and published corrections. Only published corrections qualify.",
        "data/private/reviewer-labels/switcher-splits-v1": "Private split assignments and receipt.",
        "data/annotations/paired_review_600_v1/human/decisions.sqlite3": "Human paired review.",
        "data/annotations/plot_site_state_v1/decisions.sqlite3": "Primary rubric decisions.",
        "data/annotations/treated_site_state_v1/labels.sqlite3": "Treated site-state decisions.",
        "data/annotations/switcher_set_aside_annual_cards_v1/decisions.sqlite3": "Live annual decisions.",
        "data/interim/research/site_state_v13/design": "Locked split and review design.",
        "data/interim/research/switcher_set_aside_desk_20261213": "Frozen queue and evidence for the open review.",
        "metadata/checkpoints/parcel_drive.json": "Private upload receipts with file IDs, sizes and checksums.",
        "data/interim/research/cmap_training_sample_v1/cloud_release": "Private training asset manifest and receipts.",
        "output/site-state-v12": "Frozen scores for the paper, atlas and review evidence only.",
        "output/citywide-shooting-report-v12": "Atlas treatment panel and episodes.",
        "output/vacancy-2025-five-inventories": "Separate vacancy map with its own screening rules.",
        "paper/build": "Local renders and alternative-input runs.",
        "paper/paper.pdf": "Local render. The frozen submission copy is paper/replication/Paper.pdf.",
        "sites/chicago-land/.firebase-citywide": "Generated hosting stage and release metadata.",
        "sites/chicago-land/.firebase-release": "Earlier hosting stage. Do not deploy by default.",
        "sites/chicago-land/.openai": "Local site state.",
        "data/local": "Private cloud authentication and local tools. Excluded from Git and this inventory's file listing.",
        "tmp/gcloud-sdk": "Local Google Cloud CLI used by image and hosting tools.",
        "tmp/chicago-land-host": "Separate local site checkout or stage. Outside the parent repository's Git history.",
        "tmp/chicago-pilot-publish": "Local pilot publication workspace, separate from GitHub main.",
        "tmp/chicago-citywide-aerial": "Local aerial staging and build records.",
        ".env": "Private configuration. Never distribute.",
        ".venv": "Project Python environment.",
        ".uv-cache": "Dependency cache.",
        ".pytest_cache": "Test cache.",
        ".git": "Local history, index and branch pointers. Separate from the remote snapshot.",
        "archive/migration": "Original migration journal, source checksums and working patch.",
        "archive/legacy-workspace": "Historical sources. Linked data and runtime folders point back to the live checkout.",
        "archive/legacy-source.zip": "Earlier code snapshot without the bulk data.",
        "archive/pre-github-history.bundle": "Git history before publication.",
        "archive/private-audits": "Prior private audits.",
        "archive/references": "Older reference material.",
        "archive/retired-site-state": "Retired rubric and dataset paths, initial import and any superseded label snapshots.",
        "archive/project-history": "Earlier analysis outputs, old packets, upload logs and QA. See moves.csv.",
    }.items():
        if path == "archive" or path.startswith("archive/"):
            add("Archive", path, "History only", detail)
        elif (ROOT / path).exists():
            add("Local stores", path, "Local path", detail)
    for path, note in {
        "dist/chicago-construction-2010-2025.zip": "Public source bundle from the verified main commit. Excludes local edits.",
        "dist/v12-model-inputs.zip": "Private companion with model tables, encoder and cloud locations.",
        "dist/parcel-image-index-2023.zip": "2023 crop identities and geometry for replication.",
        "output/Chicago housing replication.zip": "Local submission copy of the frozen packet.",
    }.items():
        add("Downloads", path, "Local ZIP", note)
    for name, info in release["files"].items():
        role = "Edition input"
        if name.startswith("images/"):
            role = "Original tile index" if "source_tiles" in name else "Crop index or receipt"
        elif name.startswith("inputs/records/"):
            role = "Underlying city and county records"
        elif name.startswith("inputs/tabular/"):
            role = "V13 model features"
        elif name.startswith("labels/"):
            role = "Consolidated label snapshot, rubric or audit"
        add("V13 files", (HOME / name).as_posix(), "Private edition",
            f"{role} • {info['bytes']:,} bytes • SHA-256 {info['sha256']}")
    pins = read("config/source-runs.json")["sources"]
    for path in sorted((ROOT / "metadata/manifests").glob("*/*.json")):
        name = path.parent.name
        selected = pins.get(name, {}).get("run") == path.stem
        item = read(path)
        parts = [item.get("raw_dir"), f"data/interim/{name}/{path.stem}"]
        note = f"{item['status']} • " + " • ".join(p for p in parts if p and (ROOT / p).exists())
        add("Provider receipts", path.relative_to(ROOT).as_posix(), "Selected" if selected else "Excluded", note)
    for name, spec in read(SITE + "/atlas-inputs.json")["inputs"].items():
        add("Atlas inputs", spec["folder"], "Frozen atlas",
            f"{name} • exact paths and group digest in sites/chicago-land/atlas-inputs.json")
    mapped = {row["location"] for row in rows}
    for folder, status, desc in [
        ("data/raw", "Source material", "Provider or special collection. Use only with a named source receipt."),
        ("data/interim", "Prepared", "Derived records. Use explicit runs and edition locks."),
        ("data/interim/research", "Retained", "Supporting research or prior review. Outside the current reader unless pinned."),
        ("data/annotations", "Preserved", "Review pass. Only explicit human sources named in v13_labels.py contribute."),
        ("data/processed", "Retained", "Separate derived project data."),
        ("data/cache", "Cache", "Local working copies."),
        ("metadata", "Private", "Receipts, machine state or older audits. Authoritative only where pinned."),
        ("output", "Retained", "Separate work, frozen dependency or earlier evidence. Excluded from current model selection."),
        ("output/pdf", "Retained", "Separate local document."),
        ("output/presentations", "Retained", "Presentation work and revisions."),
        ("upstream", "Separate", "External projects, patches and reviews. Inspect their own revision history."),
        ("tmp", "Scratch", "Working material. Never use for source discovery."),
        ("runs", "Run", "Generated work. Only a verified edition pointer can select a result."),
        ("dist", "Download", "Generated local download."),
        ("archive/retired-site-state/label-editions", "History only", "Earlier consolidated labels."),
    ]:
        base = ROOT / folder
        if not base.exists():
            continue
        for path in sorted(base.iterdir()):
            if path.name.startswith(("~$", ".env")):
                continue
            rel = path.relative_to(ROOT).as_posix()
            if rel in mapped:
                continue
            add(folder, rel, status, desc, url=local(rel))
    for checkout in ("tmp/chicago-land-host", "tmp/chicago-pilot-publish", "upstream/py_did_multiplegt_dyn"):
        if (ROOT / checkout / ".git").exists():
            head = git("-C", checkout, "rev-parse", "HEAD").strip()
            branch = git("-C", checkout, "branch", "--show-current").strip() or "detached"
            remotes = git("-C", checkout, "remote").splitlines()
            note = "Configured remotes " + ", ".join(remotes) if remotes else "No configured remote"
            add("Separate repositories", checkout, "Independent Git", f"{branch} at {head}. {note}. Local metadata only.")
    for name in ("citywide", "data", "evidence", "paper", "pilot", "ward27"):
        add("Local atlas", SITE + "/dist/" + name, "Generated layers",
            "Local atlas build. Tracked exceptions appear under GitHub main.")
    for p in ("data", "output", "metadata", "tmp", "upstream", ".venv"):
        old = "archive/legacy-workspace/" + p
        if (ROOT / old).resolve() == (ROOT / p).resolve():
            add("Archive", old, "Live junction", f"Alias of live {p}/. Never write or recursively back up via this link.", url="")
    return guides

def archive_rows(rows, cloud):
    def history(path, old, note, size=""):
        dest = ROOT / path
        require(dest.resolve().is_relative_to(ROOT / "archive") and dest.exists(), f"Missing archive path {dest}")
        if size:
            require(dest.stat().st_size == int(size), f"Archive size changed at {dest}")
        rows.append(dict(group="Archive moves", location=path, status="History only",
                         description=f"Formerly {old}. {note}", url=local(path)))
    with (ROOT / HISTORY / "moves.csv").open(encoding="utf-8-sig", newline="") as fh:
        for item in csv.DictReader(fh):
            history(item["archived"], item["original"], item["reason"], item["bytes"])
    with (ROOT / "archive/retired-site-state/original-paths.csv").open(encoding="utf-8-sig", newline="") as fh:
        for item in csv.DictReader(fh):
            def relative(value):
                return value.replace("\\", "/").split("/vacant_lots/")[-1]
            history(relative(item["archived_path"]), relative(item["old_path"]), "Retired from site-state work.")
    old = ROOT / "archive/legacy-workspace"
    for folder in ("scripts", "src", "config", "docs", "notebooks", "context", "model", "paper", "tests"):
        path = old / folder
        if not path.is_dir() or path.resolve() != path:
            continue
        # Inventory only the prior source tree. Never walk the shared data junctions.
        import os
        for base, dirs, files in os.walk(path, followlinks=False):
            dirs[:] = [d for d in dirs if d != "__pycache__" and (Path(base)/d).resolve() == Path(base)/d]
            for file in files:
                rel = (Path(base) / file).relative_to(ROOT).as_posix()
                rows.append(dict(group="Earlier source", location=rel, status="History only",
                                 description="Prior workspace. Do not run from here.", url=local(rel)))
    for obj in cloud["historical_pilot_receipts"]["objects"]:
        dest = HISTORY + "/" + obj["local_path"]
        require(digest(dest) == obj["local_sha256"], f"Historical pilot checksum differs at {dest}")
        rows.append(dict(group="Cloud Storage", location=obj["uri"], status=f"HTTP {obj['status']}",
                         description=f"Historical pilot. Verified copy in {dest}. Back up separately.", url=local(dest)))


def remote_rows(rows, cloud, drive):
    def add(group, path, state, desc, url=""):
        rows.append(dict(group=group, location=path, status=state, description=desc, url=url))
    add("Live review", "scripts/review_switcher_site_states.py", "Annual cards",
        "Use this launcher for the existing review queue. Keep the session private.", local("scripts/review_switcher_site_states.py"))
    for project in cloud["projects"]:
        add("Google Cloud", project["project"], "Project", project["bucket"], project["url"])
        run = project["cloud_run"]
        if "unavailable" in run:
            add("Cloud Run", project["project"], "Unknown", run["region"] + " • " + run["unavailable"])
        for service in run["services"]:
            add("Cloud Run", service["name"], "Deployed snapshot",
                "Private evidence and aerial gateway • " + service["latestReadyRevision"], project["url"])
        for site in project.get("firebase_hosting", {}).get("sites", []):
            add("Firebase Hosting", site["name"], "Deployed snapshot",
                site["latest"]["version"]["name"] + " • " + site["latest"]["releaseTime"], site["defaultUrl"])
    for entry in cloud["object_groups"]:
        uri = entry["uri"]
        note = f"{entry['listed_objects']:,} objects • {entry['listed_bytes']:,} bytes"
        if "local_references" in entry:
            note += f" • {entry['matching_generations']:,} of {entry['local_references']:,} referenced versions found"
        add("Cloud Storage", uri, "Remote snapshot", note, "https://console.cloud.google.com/storage/browser/" + uri[5:])
        for part, count in entry.get("child_prefix_counts", {}).items():
            add("Atlas storage", uri + part, "Remote snapshot", f"{count:,} objects in atlas release")
    for entry in drive["files"]:
        if entry["mimeType"].endswith(".folder"):
            add("Google Drive", entry["name"], "Unselected", "Separate subfolder. Contents outside the upload check.",
                "https://drive.google.com/drive/folders/" + entry["id"])
    for name in ("README.md", "remote-github.json", "remote-cloud.json", "remote-drive.json", "drive.csv", "cloud-archives.csv",
                 "cloud-inputs.csv", "inventory.csv"):
        add("Private inventory", "metadata/workspace/" + name, "Local index", "Keep these records private.", name)


def build(release, remote):
    rows = []
    cloud, drive = [read(OUT / f"remote-{name}.json") for name in ("cloud", "drive")]
    count, states = git_rows(remote, rows)
    uploads = drive_inventory(drive)
    guides = locations(release, cloud, drive, uploads, remote, rows)
    archive_rows(rows, cloud)
    with (OUT / "cloud-archives.csv").open(encoding="utf-8", newline="") as f:
        images = list(csv.DictReader(f))
    require(len(images) == len({entry["uri"] for entry in images}) == cloud["v13_crop_archives"]["local_references"]
            and all(sum(int(entry[key]) for entry in images) == release["population"]["plot_years"]
                    for key in ("close_images", "wide_images")), "Cloud image inventory and V13 differ")
    with (OUT / "cloud-inputs.csv").open(encoding="utf-8", newline="") as f:
        parts = {r["uri"]: r for r in csv.DictReader(f) if r["kind"] == "tensor"}
    tensors = read(HOME / "inputs/tensors.json")["tensor_parts"]
    require(len(parts) == len(tensors) and all(
        all(parts[t["uri"]][k] == str(t[k]) for k in ("sha256", "bytes", "generation")) for t in tensors
    ), "Cloud tensor inventory and V13 differ")
    remote_rows(rows, cloud, drive)
    summaries = [
        ("GitHub main", count, "files at the checked commit"),
        ("Saved on branch", states["Saved on branch"], "local changes preserved on a checked branch outside main"),
        ("Local edits", states["Local edits"], "changes beyond the recorded branches"),
        ("Local only", states["Local only"], "Git-visible paths absent from main, excluding ignored stores"),

    ]
    date = datetime.now().astimezone().isoformat(timespec="minutes")
    model = dict(as_of=f"{date} local • GitHub {remote['checked_local_date']} Chicago • Cloud {cloud['checked_utc'][:10]} UTC",
                 commit=remote["heads"]["main"], repo_url=remote["url"],
                 summary=[dict(name=k, value=f"{n:,}", note=s) for k, n, s in summaries], guides=guides, rows=rows)
    template = (ROOT / "scripts/workspace_manifest.html").read_text(encoding="utf-8")
    require(template.count("__INVENTORY_JSON__") == 1, "Unexpected inventory template")
    html = template.replace("__INVENTORY_JSON__", json.dumps(model, ensure_ascii=True).replace("<", r"\u003c"))
    with TemporaryDirectory(dir=OUT) as tmp:
        temp = Path(tmp)
        write_csv(temp / "inventory.csv", rows)
        write_csv(temp / "drive.csv", uploads)
        (temp / "index.html").write_text(html, encoding="utf-8")
        for name in ("inventory.csv", "drive.csv", "index.html"):
            (temp / name).replace(OUT / name)
    print(len(rows), "inventory rows.", summaries)
    print(OUT / "index.html")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["public", "check", "manifest"])
    args = parser.parse_args()
    packet = check_packet()
    if args.action != "public":
        remote = read(OUT / "remote-github.json")
        current = check_local(packet, remote["heads"]["main"])
        if args.action == "manifest":
            build(current, remote)
