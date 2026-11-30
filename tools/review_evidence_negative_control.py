"""Run the same integrated rejection cases on pinned old and candidate code."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
BASE = "6e8be13713f8cf2acdcd5d54e2625ed9fb1b8380"
CASES = [
    "new_claim_requires_receipt_before_advancing",
    "later_unrelated_fix_cannot_replace_original_source",
    "cannot_omit_description_by_only_covering_title",
    "partial_implementation_cannot_claim_readiness",
    "attachment_display_name_cannot_be_observation",
    "invented_screenshot_text_cannot_be_an_original_quote",
    "static_pass_cannot_mark_unverified_platform_ready",
    "verified_target_requires_frozen_head_observation",
    "stale_test_head_cannot_prove_current_tests",
    "unknown_ci_id_cannot_prove_tests",
    "unknown_skill_cannot_be_recorded_as_loaded",
    "incomplete_static_review_cannot_pass",
    "changed_context_bytes_fail_before_status_advance",
    "target_scope_cannot_omit_account",
    "code_reference_cannot_point_to_stale_head",
    "untrusted_ci_can_pass_static_but_cannot_prove_tests",
]
RUNNER = '''
import json, unittest
from test_review_evidence import EvidenceTests
suite = unittest.TestSuite(EvidenceTests("test_" + name) for name in json.loads(__import__("sys").argv[1]))
r = unittest.TextTestRunner(verbosity=2).run(suite)
print(json.dumps({"run":r.testsRun,"failed":[t.id() for t,_ in r.failures],"errors":[t.id() for t,_ in r.errors]}))
'''


def run(path):
    env = {**os.environ, "PYTHONPATH": str(path / "tests")}
    result = subprocess.run([sys.executable, "-c", RUNNER, json.dumps(CASES)], cwd=path, env=env,
                            text=True, capture_output=True, check=True)
    # Runner deliberately returns 0 so the comparison can inspect both outcomes.
    return json.loads(result.stdout), result.stderr


def main():
    dest = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT.parent / "negative-control"
    dest.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="ls21-negative-") as tmp:
        old = Path(tmp)
        data = subprocess.check_output(["git", "archive", BASE], cwd=ROOT)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            archive.extractall(old, filter="data")
        shutil.copy(ROOT / "tests/test_review_evidence.py", old / "tests/test_review_evidence.py")
        baseline, old_log = run(old)
        candidate, new_log = run(ROOT)
    (dest / "baseline.log").write_text(old_log)
    (dest / "candidate.log").write_text(new_log)
    summary = {"base": BASE, "candidate_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
               "candidate_worktree_dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT)),
               "cases": CASES, "baseline": baseline, "candidate": candidate,
               "interpretation": "Old code accepts malformed evidence and advances to human_acceptance; candidate routes it to awaiting_verification. This is not model quality evaluation."}
    (dest / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    assert baseline["run"] == len(CASES) and len(baseline["failed"]) == len(CASES) and not baseline["errors"], baseline
    assert candidate["run"] == len(CASES) and not candidate["failed"] and not candidate["errors"], candidate
    print(f"old: {len(CASES)} behavioral assertion failures, 0 errors; candidate: {len(CASES)} passed")


if __name__ == "__main__":
    main()
