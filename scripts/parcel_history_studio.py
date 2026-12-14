"""Keep the original launcher on the same release as model/viewer.py."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "model"))
from viewer import main

if __name__ == "__main__":
    main()
