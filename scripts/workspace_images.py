"""Export private cloud references offline. These indexes do not establish remote availability."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb


HOME = Path("data/site-state/v13")
TABLES = Path("data/interim/research/cmap_training_sample_v1/cloud_release")


def checked(path, expected):
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError(f"Changed inventory source {path}")
    return path


def archives(source, release, path):
    n = release["population"]["plots"]
    with duckdb.connect(config={"threads": 2, "memory_limit": "550MB"}) as db:
        db.read_parquet(str(source("inputs/plots.parquet"))).create_view("plots")
        if db.sql("SELECT count(*), count(DISTINCT plot_id) FROM plots").fetchone() != (n, n):
            raise ValueError("Invalid V13 plot roster")
        db.execute("""CREATE TABLE references_by_view (
            uri VARCHAR, generation VARCHAR, sha256 VARCHAR, year INTEGER, crop VARCHAR, images BIGINT)""")
        for year in release["years"]:
            index = source(f"images/committed_{year}.parquet")
            db.execute("""CREATE OR REPLACE TEMP TABLE selected AS SELECT i.* FROM read_parquet(?) i
                          SEMI JOIN plots USING (plot_id) WHERE i.year = ? AND close_available AND wide_available""",
                       [str(index), year])
            if db.sql("SELECT count(*), count(DISTINCT plot_id) FROM selected").fetchone() != (n, n):
                raise ValueError(f"Missing or repeated V13 image pair in {year}")
            for crop in ("close", "wide"):
                db.execute(f"""INSERT INTO references_by_view
                    SELECT 'gs://' || {crop}_bucket || '/' || {crop}_archive_object,
                           {crop}_generation, {crop}_archive_sha256, year, '{crop}', count(*)
                    FROM selected GROUP BY ALL""")
        if db.sql("""SELECT uri FROM references_by_view GROUP BY uri
                     HAVING uri IS NULL OR count(DISTINCT generation) <> 1 OR count(DISTINCT sha256) <> 1
                     OR NOT bool_and(coalesce(regexp_full_match(generation, '[0-9]+') AND
                                             regexp_full_match(sha256, '[a-f0-9]{64}'), false)) LIMIT 1""").fetchone():
            raise ValueError("Missing or conflicting archive identity")
        # One ZIP can hold both crops. Keep its counts together to avoid double-counting storage.
        db.execute("""COPY (SELECT year, uri, generation, sha256,
                               sum(IF(crop='close', images, 0)) AS close_images,
                               sum(IF(crop='wide', images, 0)) AS wide_images
                            FROM references_by_view GROUP BY ALL ORDER BY year, uri)
                      TO ? (FORMAT CSV, HEADER)""", [str(path)])
        return db.sql("SELECT count(DISTINCT uri), sum(images) FROM references_by_view").fetchone()


def cloud_inputs(root, source, release, path):
    data = json.loads(source("inputs/tensors.json").read_bytes())
    directory = root / TABLES
    receipt = json.loads((directory / "CLOUD_TRAINING_READY.json").read_bytes())
    tables = json.loads(checked(directory / "manifest.json", receipt["manifest_sha256"]).read_bytes())
    if (data["panel_identity"] != release["tensors"]["panel_identity"]
            or len(data["tensor_parts"]) != release["tensors"]["parts"]
            or len(tables["assets"]) != receipt["table_files"]):
        raise ValueError("Unexpected cloud input manifest")
    local = {item["sha256"]: name for name, item in release["files"].items()}
    items = [("encoder", "encoder.pt", data["encoder"])]
    items.extend(("tensor", f"part_{i:03}.npz", t) for i, t in enumerate(data["tensor_parts"]))
    items.extend(("training_asset", a["path"], a) for a in tables["assets"])
    with path.open("w", encoding="utf-8", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["kind", "name", "uri", "generation", "bytes", "sha256", "v13_manifest_path"])
        for kind, name, item in items:
            uri = item["uri"] if kind != "training_asset" else f"gs://{item['bucket']}/{item['object']}"
            # The encoder is pinned by SHA-256, with no generation in the original tensor manifest.
            writer.writerow([kind, name, uri, item.get("generation", ""), item["bytes"], item["sha256"],
                             local.get(item["sha256"], "")])
    return len(items)


def export(root, output):
    pointer = json.loads((root / "data/site-state/CURRENT.json").read_bytes())
    if pointer["directory"] != HOME.as_posix() or pointer["version"] != "V13":
        raise ValueError("Expected the current V13 edition")
    release = json.loads(checked(root / HOME / "manifest.json", pointer["manifest_sha256"]).read_bytes())

    def source(name):
        return checked(root / HOME / name, release["files"][name]["sha256"])

    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as temporary:
        crops = Path(temporary) / "cloud-archives.csv"
        inputs = Path(temporary) / "cloud-inputs.csv"
        objects, images = archives(source, release, crops)
        files = cloud_inputs(root, source, release, inputs)
        for path in (crops, inputs):
            path.replace(output / path.name)
    return dict(archives=objects, image_references=images, cloud_inputs=files)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path, required=True, help="Private inventory directory")
    args = parser.parse_args()
    print(json.dumps(export(args.workspace.resolve(), args.output.resolve())))
