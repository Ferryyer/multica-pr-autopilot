import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "review_evidence_pack", Path(__file__).resolve().parents[1] / "tools/review_evidence_pack.py")
pack = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pack)


class ReplayPackTests(unittest.TestCase):
    def test_export_separates_answers_and_preserves_input_hashes(self):
        source = pack.ROOT
        labels = [case["case"] for case in pack.build_cases()]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            docs = root / "docs/review-evidence"
            docs.mkdir(parents=True)
            shutil.copytree(source / "instructions/review-evidence",
                            root / "instructions/review-evidence")
            for name in ("prompt-baseline.json", "protocol.md"):
                shutil.copyfile(source / "docs/review-evidence" / name, docs / name)
            with patch.object(pack, "ROOT", root), patch.object(pack, "DOCS", docs):
                with contextlib.redirect_stdout(io.StringIO()):
                    pack.main()
            inputs = json.loads((docs / "replay-cases.json").read_text())
            for case in inputs:
                self.assertNotIn("ground_truth", case)
                self.assertNotIn(case["case"], labels)
                self.assertNotIn(case["claim"], labels)
            expected = json.loads((docs / "replay-expected.json").read_text())
            self.assertEqual([case["case"] for case in inputs],
                             [case["case"] for case in expected])
            self.assertEqual([case["label"] for case in expected], labels)
            manifest = json.loads((docs / "replay-manifest.json").read_text())
            self.assertEqual([row["input_sha256"] for row in manifest["cases"]],
                             [hashlib.sha256(json.dumps(case, sort_keys=True).encode()).hexdigest()
                              for case in inputs])
