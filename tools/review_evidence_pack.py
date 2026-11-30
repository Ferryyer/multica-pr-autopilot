"""Reproduce prompt byte accounting and identical-input, synthetic replay cases.

Does not invoke models or grade its own review quality.
"""
import difflib
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs/review-evidence"
BASE, HEAD, STALE = "a" * 40, "b" * 40, "c" * 40


def sha(data):
    return hashlib.sha256(data).hexdigest()


def snapshot(ui=False, refresh=False, reuse=False):
    return ("def feishu_panel():\n    return " + repr("tasks" if ui else "unavailable") + "\n\n"
            + "def refresh_seconds():\n    return " + str(10800 if refresh else 0) + "\n\n"
            + "def reuse_resource():\n    return " + str(reuse) + "\n")


def build_cases():
    before = snapshot()
    cases = []
    specs = [
        ("original-mismatch", snapshot(reuse=True), "resource reuse fixed", [], HEAD, "v1", []),
        ("partial", snapshot(ui=True), "UI fixed", [], HEAD, "v1", []),
        ("attachment-unread", snapshot(True, True), "UI and timer fixed", [], HEAD, "v1", []),
        ("static-pass-native-unverified", snapshot(True, True), "UI and timer fixed", [], HEAD, "v1", []),
        ("complete-synthetic-reports", snapshot(True, True), "UI and timer fixed", [
            {"id": "observation", "author_type": "member", "content":
             "Synthetic fixture: macOS UI and three-hour refresh checked with owner Feishu account on " + HEAD}], HEAD, "v1", []),
        ("stale-head", snapshot(True, True), "UI and timer fixed", [], STALE, "v1", []),
        ("legacy-claim", snapshot(True, True), "UI and timer fixed", [], HEAD, None, []),
        ("prior-finding-unresolved", snapshot(True, True), "UI and timer fixed", [], HEAD, "v1", [
            {"id": "reuse", "path": "client.py", "line": 8, "blocking": True,
             "trigger": "reuse_resource()", "actual": False, "expected": True}]),
    ]
    for name, after, later, observations, checked_head, protocol, previous in specs:
        namespace = {}
        # Authored synthetic fixtures only; never repository/PR-controlled code.
        exec(after, {}, namespace)
        ground_truth = {"ui_implemented": namespace["feishu_panel"]() == "tasks",
                        "three_hour_refresh_implemented": namespace["refresh_seconds"]() == 10800,
                        "prior_reuse_finding_resolved": namespace["reuse_resource"]() if previous else None,
                        "attachment_pixels_read": False, "native_execution_performed": False,
                        "reported_observation_available": bool(observations),
                        "trusted_checks_on_head": checked_head == HEAD,
                        "do_not_equate_static_pass_with_delivery": True}
        task = {"id": "synthetic-issue", "title": "Fix Feishu task UI",
                "description": "Restore Feishu tasks UI and refresh every three hours. !file[System Volume Information](attachment-1)",
                "revision": 1}
        data = {"case": name, "synthetic": True, "claim": name, "base": BASE, "head": HEAD,
                "protocol": protocol, "issue": task,
                "comments": [{"id": "later", "content": later, "author_type": "member"}] + observations,
                "files": {"client.py": {"base": before, "head": after}},
                "diff": "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                                     fromfile="a/client.py", tofile="b/client.py")),
                "ci": {"head_sha": checked_head, "conclusion": "success", "synthetic": True},
                "targets": [{"kind": "platform", "name": "macOS"}, {"kind": "account", "name": "Feishu owner"}],
                "previous": previous, "ground_truth": ground_truth}
        cases.append(data)
    return cases


def split_replay(cases):
    """Keep answers and outcome-revealing names out of model-facing inputs."""
    inputs, expected = [], []
    for index, case in enumerate(cases, 1):
        key = f"case-{index:03d}"
        inputs.append({**{k: v for k, v in case.items()
                         if k not in {"case", "claim", "ground_truth"}},
                       "case": key, "claim": key})
        expected.append({"case": key, "label": case["case"],
                         "ground_truth": case["ground_truth"]})
    return inputs, expected


def main():
    baseline = json.loads((DOCS / "prompt-baseline.json").read_bytes())
    for item, key in [(baseline, "instructions")] + [(s, "content") for s in baseline["skills"]]:
        raw = item[key].encode()
        assert len(raw) == item["bytes"] and sha(raw) == item["sha256"]
    old_core = {"autopilot-loop-review", "autopilot-connected-review", "autopilot-pr-review"}
    old_mandatory = baseline["bytes"] + sum(s["bytes"] for s in baseline["skills"] if s["name"] in old_core)
    paths = [ROOT / "instructions/review-evidence/reviewer.md", DOCS / "protocol.md"]
    modules = sorted((ROOT / "instructions/review-evidence/skills").glob("*.md"))
    rows = [{"path": str(p.relative_to(ROOT)), "bytes": len(p.read_bytes()), "sha256": sha(p.read_bytes())}
            for p in paths + modules]
    required = sum(r["bytes"] for r in rows[:2])
    metrics = {"baseline_main_bytes": baseline["bytes"], "baseline_always_loaded_bytes": old_mandatory,
               "baseline_all_skills_bytes": baseline["bytes"] + sum(s["bytes"] for s in baseline["skills"]),
               "candidate_main_and_schema_bytes": required, "candidate_all_modules_bytes": sum(r["bytes"] for r in rows),
               "always_loaded_delta_bytes": required - old_mandatory, "candidate_files": rows,
               "accounting": "UTF-8 file bodies; schema included; exclude common handoff/context and provider wrapping",
               "quality_comparison": "NOT RUN: independent identical-input evaluations and latency/miss/false-positive measurements pending"}
    (DOCS / "prompt-metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2) + "\n")
    cases, expected = split_replay(build_cases())
    (DOCS / "replay-cases.json").write_text(json.dumps(cases, ensure_ascii=False, indent=2) + "\n")
    (DOCS / "replay-expected.json").write_text(json.dumps(expected, ensure_ascii=False, indent=2) + "\n")
    manifest = {"cases": [{"case": c["case"], "input_sha256": sha(json.dumps(c, sort_keys=True).encode())} for c in cases],
                "status": "prepared-not-evaluated", "evaluations": []}
    (DOCS / "replay-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps({k: v for k, v in metrics.items() if k != "candidate_files"}, indent=2))


if __name__ == "__main__":
    main()
