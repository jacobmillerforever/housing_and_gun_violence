"""Prepare, refresh or verify the private V13 data. No model jobs."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from v13_data import build, current_release, current_scores, refresh_labels


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "refresh-labels", "check", "status"))
    args = parser.parse_args()
    try:
        if args.action == "build":
            build(ROOT)
        if args.action == "refresh-labels":
            refresh_labels(ROOT)
        dest = current_release(ROOT, deep=args.action == "check")
        m = json.loads((dest / "manifest.json").read_bytes())
        labels, pop = m["labels"], m["population"]
        score = current_scores(ROOT, dest)
        print(json.dumps(dict(release=str(dest), plots=pop["plots"], paper=pop["paper_plots"],
                              plot_years=pop["plot_years"], indexed_images=m["images"]["indexed_images"],
                              current_decisions=labels["rows"], supervised=labels["supervised_by_split"],
                              held=labels["held_by_reason"], review=labels["review"],
                              scores=str(score) if score else None), indent=2))
    except (OSError, ValueError, KeyError) as exc:
        parser.error(f"Cannot use the current V13 data. {exc}")


if __name__ == "__main__":
    main()
