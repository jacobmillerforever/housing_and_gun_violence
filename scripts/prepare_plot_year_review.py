"""Prepare the local administrative review catalog without images or scores."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from chicago_infill.plot_year_review import prepare_review, prepare_cmap

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "data/interim/research/plot_year_review_v1")
    args = parser.parse_args()
    metadata = prepare_review(ROOT, args.output)
    metadata["cmap_years"] = prepare_cmap(ROOT, args.output)
    (args.output / "preparation.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(metadata, indent=2))
