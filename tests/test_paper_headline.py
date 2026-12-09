"""The published V12 histories and the paper's citywide estimate travel together."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PublishedEditionTests(unittest.TestCase):
    def test_paper_uses_released_model_and_histories(self):
        model = ROOT / "model/release"
        scores = json.loads((model / "SCORES_VERIFIED.json").read_bytes())
        paper = json.loads((ROOT / "paper/release.json").read_bytes())
        with (model / "MODEL_LOCKED.json").open("rb") as stream:
            model_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        self.assertEqual(model_digest, scores["model_sha256"])
        self.assertEqual(model_digest, paper["model_lock_sha256"])
        self.assertEqual(scores["histories_sha256"], paper["histories_parquet_sha256"])

    def test_frozen_data_reproduce_published_headline(self):
        result = subprocess.run(
            [sys.executable, "paper/update.py", "estimate", "--data-dir",
             "paper/replication/data", "--through", "2025"],
            cwd=ROOT, capture_output=True, text=True, check=True,
        )
        estimate = json.loads(result.stdout)
        self.assertEqual(estimate["plots"], 488506)
        self.assertEqual(estimate["switching_groups"], 621)
        self.assertEqual(estimate["treated_group_years"], 5207)
        self.assertEqual(round(estimate["estimate"], 3), -0.128)
        self.assertAlmostEqual(estimate["se"], 0.0580972744, places=8)
        self.assertEqual(round(estimate["lower95"], 3), -0.242)
        self.assertEqual(round(estimate["upper95"], 3), -0.015)


if __name__ == "__main__":
    unittest.main()
