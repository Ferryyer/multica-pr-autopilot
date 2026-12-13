"""Tests for two-stage orthogonal review: local baseline + joint batch MergeReview."""

import base64
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from uuid import uuid4

from merge_review import MergeReview, compute_coupling, parse_merge_review
from relay import Relay, encoded
from team_review import REVIEW, TeamReview, local_baseline_errors

ROOT = Path(__file__).resolve().parents[1]
WRAPPERS = ROOT / "wrappers"
REPO = "acme/app"


def make_git_repo():
    """Create a real bare mirror + helper to build commits/branches for coupling & baseline tests."""
    root = Path(tempfile.mkdtemp(prefix="autopilot-merge-test-")).resolve()
    work = root / "work"
    mirror = root / "mirrors" / "acme--app.git"
    mirror.parent.mkdir(parents=True, mode=0o700)
    work.mkdir()
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def git(*args, cwd=work):
        return subprocess.check_output(["git", *args], cwd=cwd, env=env, text=True).strip()

    git("init", "-q", "-b", "main")
    (work / "REVIEW.md").write_text("# Review contracts\nPreserve invariants.\n")
    (work / "shared.py").write_text("def calc(x):\n    return x + 1\n")
    git("add", ".")
    git("commit", "-qm", "initial")
    base = git("rev-parse", "HEAD")
    subprocess.check_call(["git", "clone", "-q", "--bare", str(work), str(mirror)], env=env)
    mirror.chmod(0o700)

    def branch_commit(branch, files, parent=base):
        git("checkout", "-q", "-B", branch, parent)
        for rel, content in files.items():
            target = work / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content)
        git("add", ".")
        git("commit", "-qm", f"change {branch}")
        sha = git("rev-parse", "HEAD")
        git("push", "-q", str(mirror), f"+HEAD:refs/heads/{branch}")
        return sha

    return root, mirror, base, branch_commit, git


class BatchNative:
    def __init__(self):
        self.issues = {}
        self.runs = {}
        self.events = {}
        self.comments = {}
        self.suppressed_comments = []
        self.added_comments = []

    def cli(self, *args):
        if args[:3] == ("project", "workflow", "get"):
            return {"workflow": {"id": "wf", "steps": [
                {"status_key": "started_3", "handler": {"type": "agent", "id": "developer"}},
                {"status_key": REVIEW, "handler": {"type": "agent", "id": "reviewer1"},
                 "next_status_key": "merge_review"},
                {"status_key": "merge_review", "handler": {"type": "none"},
                 "next_status_key": "done"},
                {"status_key": "done", "handler": {"type": "none"}},
            ]}}
        if args[:3] == ("project", "resource", "list"):
            return [{"resource_type": "github_repo",
                     "resource_ref": {"url": f"https://github.com/{REPO}", "ref": "main"}}]
        assert args[0] == "issue"
        verb = args[1]
        if verb == "get":
            return copy.deepcopy(self.issues[args[2]])
        if verb == "runs":
            return copy.deepcopy(self.runs.get(args[2], []))
        if verb == "timeline":
            return copy.deepcopy(self.events.get(args[2], []))
        if verb == "comment" and args[2] == "list":
            return copy.deepcopy(self.comments.get(args[3], []))
        if verb == "comment" and args[2] == "add":
            self.added_comments.append((args[3], args[5]))
            return {}
        if verb == "list":
            status = args[args.index("--status") + 1]
            found = [copy.deepcopy(i) for i in self.issues.values() if i["status"] == status]
            return {"issues": found, "has_more": False}
        raise AssertionError(f"unexpected cli args: {args}")

    def api(self, method, path, data):
        if method == "POST" and path.endswith("/comments"):
            issue_id = path.split("/")[3]
            self.suppressed_comments.append((issue_id, data["content"], data.get("suppress_agent_ids")))
            return {}
        assert method == "PUT" and path.startswith("/api/issues/")
        issue_id = path.rsplit("/", 1)[1]
        issue = self.issues[issue_id]
        assert data["expected_revision"] == issue["revision"]
        old_status = issue["status"]
        issue["status"] = data["status"]
        for k in ("assignee_type", "assignee_id"):
            if k in data:
                issue[k] = data[k]
        if data["status"] == REVIEW:
            issue.update(assignee_type="agent", assignee_id="reviewer1")
        issue["revision"] += 1
        self.events.setdefault(issue_id, []).append({
            "id": f"ev-{issue['revision']}", "action": "status_changed",
            "created_at": "2026-11-26T12:00:00Z", "actor_type": "member", "actor_id": "owner",
            "details": {"from": old_status, "to": data["status"]},
        })
        if data["status"] == REVIEW or (not data.get("suppress_run", False) and issue.get("assignee_type") == "agent"):
            self.runs.setdefault(issue_id, []).insert(0, {
                "id": str(uuid4()), "agent_id": issue["assignee_id"], "status": "queued",
                "kind": "direct", "issue_id": issue_id, "workspace_id": "ws",
                "handoff_note": data.get("handoff_note"),
            })
        return copy.deepcopy(issue)


class MergeReviewPipelineTests(unittest.TestCase):
    def setUp(self):
        self.root, self.mirror, self.base, self.branch_commit, self.git = make_git_repo()
        self.addCleanup(shutil.rmtree, self.root)
        self.native = BatchNative()
        self.now = 1_000.0
        self.tip = self.base
        self.prs = {}
        self.pr_files = {}
        self.merged_prs = []
        self.gh_check_calls = 0

        config = {
            "database": str(self.root / "relay.sqlite3"),
            "workspace_id": "ws",
            "rules": [],
            "team_review": {
                "reviewer": "reviewer1",
                "workflow": "wf",
                "owner": "owner",
                "delivery_status": "started_3",
                "pass_status": "done",
                "handback_status": "unstarted_2",
                "mirror_root": str(self.root / "mirrors"),
                "merge_review": {
                    "status": "merge_review",
                    "reviewer": "reviewer2",
                    "batch_size": 4,
                    "batch_window_seconds": 30,
                    "direct_merge": True,
                    "legacy_targets": ["started_2"],
                },
                "projects": {
                    "proj": {
                        "developer": "developer",
                        "repository": REPO,
                        "branch": "main",
                        "local_baseline_check": True,
                        "checks": [],
                        "recover_missing_handoff": True,
                    }
                },
            },
        }
        self.relay = Relay(config, self.native)
        self.review1 = TeamReview(self.relay, self.github, self.materialize_single)
        self.review2 = MergeReview(self.relay, self.github, self.merge_pr,
                                   self.materialize_batch, clock=lambda: self.now)
        self.assertTrue(self.review1.project_binding("proj", config["team_review"]["projects"]["proj"]))

    def materialize_single(self, mirror_root, claim, branch):
        for ref, sha in (("base", claim["base"]), ("head", claim["head"])):
            subprocess.check_call(
                ["git", f"--git-dir={self.mirror}", "update-ref",
                 f"refs/autopilot-review/{claim['claim']}/{ref}", sha]
            )
        return str(self.mirror)

    def materialize_batch(self, mirror_root, repo, base_ref, base, batch_id, items):
        subprocess.check_call(
            ["git", f"--git-dir={self.mirror}", "update-ref",
             f"refs/autopilot-merge/{batch_id}/base", base]
        )
        for item in items:
            subprocess.check_call(
                ["git", f"--git-dir={self.mirror}", "update-ref",
                 f"refs/autopilot-merge/{batch_id}/pr-{item['pr']}", item["head"]]
            )
        return str(self.mirror), compute_coupling(self.mirror, base, items)

    def github(self, route, paginate=False):
        if "/check-runs?" in route:
            self.gh_check_calls += 1
            return [{"total_count": 0, "check_runs": []}]
        if route.endswith("/status"):
            return {"total_count": 0, "state": "pending"}
        if "/git/ref/heads/" in route:
            return {"object": {"sha": self.tip}}
        if "REVIEW.md" in route:
            content = (self.root / "work/REVIEW.md").read_bytes()
            return {"type": "file", "content": base64.b64encode(content).decode()}
        if "/files?" in route:
            num = int(route.split("/pulls/")[1].split("/")[0])
            return [self.pr_files[num]]
        if "/pulls/" in route:
            num = int(route.rsplit("/", 1)[1])
            pr = copy.deepcopy(self.prs[num])
            pr["base"]["sha"] = self.tip
            return pr
        raise AssertionError(f"unexpected github route: {route}")

    def merge_pr(self, route, head):
        num = int(route.rsplit("/", 1)[1])
        pr = self.prs[num]
        assert pr["head"]["sha"] == head
        new_tip = self.branch_commit(f"merged-{num}", {f"merged_{num}.txt": head}, parent=self.tip)
        self.tip = new_tip
        pr.update(merged=True, state="closed", merge_commit_sha=new_tip)
        self.merged_prs.append(num)
        return {"merged": True, "sha": new_tip}

    def create_delivered_pr(self, idx, files, high_risk=False):
        issue_id = str(uuid4())
        ident = f"TASK-{100 + idx}"
        head = self.branch_commit(f"feat-{idx}", files)
        self.native.issues[issue_id] = {
            "id": issue_id, "identifier": ident, "status": "started_3", "workspace_id": "ws",
            "project_id": "proj", "revision": 1, "assignee_type": "agent", "assignee_id": "developer",
            "title": f"Task {ident}", "description": f"Implement {ident}",
            "updated_at": "2026-11-26T12:00:00Z",
        }
        self.prs[idx] = {
            "number": idx, "state": "open", "draft": False, "mergeable": True, "merged": False,
            "body": f"Closes {ident}", "labels": [], "changed_files": len(files),
            "additions": 20, "deletions": 2,
            "base": {"sha": self.tip, "ref": "main", "repo": {"full_name": REPO}},
            "head": {"sha": head, "ref": f"feat-{idx}", "repo": {"full_name": REPO}},
        }
        self.pr_files[idx] = [{"filename": name} for name in files]
        if high_risk:
            self.prs[idx]["labels"] = [{"name": "manual-review"}]
        receipt = {"issue": issue_id, "repository": REPO, "pr": idx, "base_ref": "main",
                   "head_ref": f"feat-{idx}", "head": head, "ready": True}
        run = {"id": f"dev-{idx}", "agent_id": "developer", "status": "completed", "kind": "direct",
               "issue_id": issue_id, "workspace_id": "ws",
               "result": {"output": "```pr-delivery\n" + json.dumps(receipt) + "\n```"}}
        self.native.runs[issue_id] = [run]
        return issue_id, head

    def pass_single_review(self, issue_id):
        self.review1.scan(self.native.issues[issue_id])
        self.assertEqual(self.native.issues[issue_id]["status"], REVIEW)
        run = self.native.runs[issue_id][0]
        claim = json.loads(run["handoff_note"])
        rev = {"claim": claim["claim"], "base": claim["base"], "head": claim["head"],
               "outcome": "pass", "summary": "单分支审查通过", "findings": [], "resolved": []}
        run.update(status="completed", result={"output": "```pr-review\n" + json.dumps(rev) + "\n```"})
        self.review1.tick()
        self.assertEqual(self.native.issues[issue_id]["status"], "merge_review")

    def test_batch_rejects_duplicate_or_incomplete_check_pages(self):
        item = {"id": 2, "app": {"slug": "github-actions"}, "name": "ci",
                "head_sha": self.base, "status": "completed", "conclusion": "success",
                "pull_requests": [{"number": 5, "head": {"sha": self.base}}]}
        project = {"checks": [{"app": "github-actions", "name": "ci"}]}
        for pages in ([], [{"total_count": 101, "check_runs": [item]}],
                      [{"total_count": 2, "check_runs": [item, item]}]):
            with self.subTest(pages=len(pages)):
                def github(route, paginate=False, pages=pages):
                    self.assertIn("/check-runs?", route)
                    return pages
                self.review2.gh = github
                self.assertFalse(self.review2.checks_ok(project, REPO, 5, self.base, [{"id": 2}]))

    def test_batch_merge_needs_the_recorded_success_and_the_latest_green_result(self):
        project = {"checks": [{"app": "github-actions", "name": "ci"}]}
        original = {"app": {"slug": "github-actions"}, "name": "ci", "id": 2,
                    "pull_requests": [{"number": 5, "head": {"sha": self.base}}],
                    "head_sha": self.base, "status": "completed", "conclusion": "success"}
        current = dict(original, id=3)
        checks = [current]

        def github(route, paginate=False):
            if "/check-runs?" in route:
                return [{"total_count": len(checks), "check_runs": checks}]
            return self.github(route, paginate)

        self.review2.gh = github

        def allowed(proof):
            return self.review2.checks_ok(project, REPO, 5, self.base, proof)

        self.assertFalse(allowed([{"id": 2}]))
        checks.append(original)
        self.assertTrue(allowed([{"id": 2}]))
        self.assertFalse(allowed([{"id": 2, "name": "different"}]))
        self.assertFalse(allowed([{"id": 2, "head_sha": "c"*40}]))
        self.assertFalse(allowed([{"id": 2}, {"id": 2}]))
        current["pull_requests"] = [{"number": 6, "head": {"sha": self.base}}]
        self.assertFalse(allowed([{"id": 2}]))
        current["pull_requests"] = original["pull_requests"]
        current["status"] = "queued"
        self.assertFalse(allowed([{"id": 2}]))
        current["status"] = "completed"
        original["conclusion"] = "failure"
        self.assertFalse(allowed([{"id": 2}]))

    def test_local_baseline_skips_cloud_checks_and_blocks_dirty_or_secret_diffs(self):
        issue_id, _ = self.create_delivered_pr(1, {"app.py": "x = 1\n"})
        self.assertEqual(self.gh_check_calls, 0)
        self.review1.scan(self.native.issues[issue_id])
        self.assertEqual(self.gh_check_calls, 0)  # Zero cloud check-run queries!
        self.assertEqual(self.native.issues[issue_id]["status"], REVIEW)

        bad_issue, bad_head = self.create_delivered_pr(
            2, {"restricted-assets/private.png": "secret", "key.pem": "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n"}
        )
        errors = local_baseline_errors(self.mirror, self.base, bad_head)
        self.assertTrue(any("restricted_path" in e for e in errors))
        self.assertTrue(any("private_key" in e for e in errors))
        self.review1.scan(self.native.issues[bad_issue])
        self.assertEqual(self.native.issues[bad_issue]["status"], "started_3")

    def test_four_prs_are_reviewed_simultaneously_in_one_batch_and_routed_cleanly(self):
        # PR 11, 12, and 13 (even sensitive auth/ path): compatible -> sequential auto_merge directly to done!
        # PR 14: semantically coupled with PR 11 -> returned to started_3 (推送中)!
        i11, h11 = self.create_delivered_pr(11, {"mod_a.py": "def api():\n    return {'v': 2}\n"})
        i12, h12 = self.create_delivered_pr(12, {"mod_b.py": "def util():\n    return 42\n"})
        i13, h13 = self.create_delivered_pr(13, {"auth/guard.py": "ALLOW = True\n"})
        i14, h14 = self.create_delivered_pr(14, {"caller.py": "from mod_a import api\n"})
        for iid in (i11, i12, i13, i14):
            self.pass_single_review(iid)

        # Before Reviewer 2 runs, none of the 4 issues spawned separate Reviewer 2 runs.
        self.assertEqual(sum(r["agent_id"] == "reviewer2" for runs in self.native.runs.values() for r in runs), 0)

        # Reaching batch_size=4 dispatches ONE joint run on the earliest anchor issue (i11) immediately!
        self.review2.tick()
        r2_runs = [r for runs in self.native.runs.values() for r in runs if r["agent_id"] == "reviewer2"]
        self.assertEqual(len(r2_runs), 1)
        handoff = json.loads(r2_runs[0]["handoff_note"])
        self.assertEqual([item["pr"] for item in handoff["items"]], [11, 12, 13, 14])
        ctx = json.loads(Path(handoff["context_file"]).read_text())
        self.assertEqual(len(ctx["items"]), 4)
        self.assertTrue(ctx["items"][2]["risk_signals"]["deterministic_high_risk"])  # auth/guard.py

        # Reviewer 2 inspects all 4 together and routes compatible PRs directly to merge -> done
        # (no 交付核验 column), while coupled PR 14 returns to started_3 (推送中):
        batch_reply = {
            "batch": handoff["batch"], "base": handoff["base"], "context_sha256": handoff["context_sha256"],
            "outcome": "decided",
            "summary": "联合审查 4 单：#11、#12、#13 无耦合顺序自动合并直达已完成；#14 依赖 #11 新接口打回适配。",
            "merge_order": [11, 12, 13],
            "decisions": [
                {"pr": 11, "head": h11, "route": "merge", "conflicts_with": [], "reason": "独立基础改动可安全合入。"},
                {"pr": 12, "head": h12, "route": "merge", "conflicts_with": [], "reason": "与 #11 无交集。"},
                {"pr": 13, "head": h13, "route": "merge", "conflicts_with": [], "reason": "与 #11/#12 兼容可顺序合入。"},
                {"pr": 14, "head": h14, "route": "rework", "conflicts_with": [11],
                 "reason": "消费 mod_a 旧返回结构，需等 #11 合入后适配。"},
            ],
        }
        r2_runs[0].update(status="completed",
                          result={"output": "```merge-review\n" + json.dumps(batch_reply) + "\n```"})
        self.review2.tick()

        # PR 11, PR 12, and PR 13 all sequentially auto-squash-merged directly to done!
        self.assertEqual(self.merged_prs, [11, 12, 13])
        self.assertEqual(self.native.issues[i11]["status"], "done")
        self.assertEqual(self.native.issues[i12]["status"], "done")
        self.assertEqual(self.native.issues[i13]["status"], "done")
        # PR 14 returned to started_3 (推送中) with developer woken!
        self.assertEqual((self.native.issues[i14]["status"], self.native.issues[i14]["assignee_id"]),
                         ("started_3", "developer"))
        self.assertIn("#11", self.native.runs[i14][0]["handoff_note"])

    def test_awaiting_verification_routes_to_blocked_and_legacy_target_migrates(self):
        # 1. Issue migrated from dropped started_2 column (legacy claim target='started_2') is accepted!
        i31, h31 = self.create_delivered_pr(31, {"legacy.py": "LEGACY = 1\n"})
        self.pass_single_review(i31)
        with self.relay.db() as db:
            row = db.execute("SELECT claim FROM team_review WHERE issue=?", (i31,)).fetchone()
            legacy_claim = json.loads(row["claim"])
            legacy_claim["target"] = "started_2"
            db.execute("UPDATE team_review SET claim=? WHERE issue=?", (encoded(legacy_claim), i31))

        self.review2.tick()
        self.now = 1_031.0
        self.review2.tick()
        r2 = next(r for runs in self.native.runs.values() for r in runs if r["agent_id"] == "reviewer2")
        handoff = json.loads(r2["handoff_note"])
        self.assertEqual([item["pr"] for item in handoff["items"]], [31])

        # 2. Malformed / unverified receipt routes to blocked (never falsely closed as done)!
        r2.update(status="completed", result={"output": "missing receipt block", "created_at": "2026-11-26T12:05:00Z"})
        self.review2.tick()
        self.assertEqual(self.merged_prs, [])
        self.assertEqual((self.native.issues[i31]["status"], self.native.issues[i31]["assignee_id"]),
                         ("blocked", "owner"))

        # 3. Merge reviewer agent is excluded from last_pusher fallback scan.
        self.native.runs[i31].insert(0, {"id": "task-bot-run", "agent_id": "task_bot",
                                         "status": "completed", "created_at": "2026-11-26T11:00:00Z"})
        r2["created_at"] = "2026-11-26T12:05:00Z"
        self.assertEqual(self.review1.last_pusher(i31, "proj"), {"type": "agent", "id": "task_bot"})

    def test_partial_batch_waits_for_coalescing_window_then_dispatches_and_detects_git_conflict(self):
        i21, h21 = self.create_delivered_pr(21, {"shared.py": "def calc(x):\n    return x + 10\n"})
        i22, h22 = self.create_delivered_pr(22, {"shared.py": "def calc(x):\n    return x * 2\n"})
        self.pass_single_review(i21)
        self.pass_single_review(i22)

        # At t=1000 (< 30s window and only 2 < 4 items), batch waits to coalesce.
        self.review2.tick()
        self.assertEqual(sum(r["agent_id"] == "reviewer2" for runs in self.native.runs.values() for r in runs), 0)

        # At t=1031 (>= 30s window), both PRs are dispatched together, with pairwise conflict precomputed!
        self.now = 1_031.0
        self.review2.tick()
        r2 = next(r for runs in self.native.runs.values() for r in runs if r["agent_id"] == "reviewer2")
        handoff = json.loads(r2["handoff_note"])
        ctx = json.loads(Path(handoff["context_file"]).read_text())
        self.assertEqual(ctx["pairwise"][0]["status"], "conflict")
        self.assertIn("shared.py", ctx["pairwise"][0]["conflict_paths"])

    def test_batch_proof_and_multi_reviewer_wrapper_allowlist(self):
        batch = str(uuid4())
        h1 = self.branch_commit("p1", {"a.txt": "1\n"})
        h2 = self.branch_commit("p2", {"b.txt": "2\n"})
        subprocess.check_call(["git", f"--git-dir={self.mirror}", "update-ref",
                               f"refs/autopilot-merge/{batch}/base", self.base])
        subprocess.check_call(["git", f"--git-dir={self.mirror}", "update-ref",
                               f"refs/autopilot-merge/{batch}/pr-1", h1])
        subprocess.check_call(["git", f"--git-dir={self.mirror}", "update-ref",
                               f"refs/autopilot-merge/{batch}/pr-2", h2])
        fake_home = self.root / "home"
        target_mirror = fake_home / "data/multica-team-review/mirrors"
        target_mirror.mkdir(parents=True)
        shutil.copytree(self.mirror, target_mirror / "acme--app.git")
        (target_mirror / "acme--app.git").chmod(0o700)
        ctx_dir = target_mirror / "review-context"
        ctx_dir.mkdir(mode=0o700)
        raw = encoded({"batch": batch, "base": self.base}).encode()
        digest = hashlib.sha256(raw).hexdigest()
        (ctx_dir / f"merge-batch-{batch}-{digest}.json").write_bytes(raw)

        proc = subprocess.run(
            ["/usr/bin/python3", str(WRAPPERS / "review-proof.py"),
             "--batch", "acme--app.git", batch, self.base, digest, f"1:{h1}", f"2:{h2}"],
            env={"PATH": "/usr/bin:/bin", "HOME": str(fake_home)},
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["verified"])

        spec = importlib.util.spec_from_file_location("pbr", WRAPPERS / "public-bot-runtime.py")
        pbr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pbr)
        review_dir = fake_home / ".local/share/pr-reviewer-bot"
        review_dir.mkdir(parents=True)
        extra_id = str(uuid4())
        (review_dir / "reviewer-agents.json").write_text(json.dumps([extra_id]))
        self.assertIn(extra_id, pbr.allowed_agents("agy", review_dir))
        self.assertNotIn(extra_id, pbr.allowed_agents("delivery", review_dir))

    def test_merge_reviewer_instruction_template_is_bounded_and_parses(self):
        text = (ROOT / "instructions/merge-reviewer.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(text), 6000)
        blocks = [b for b in text.split("```merge-review\n")[1:]]
        sample = json.loads(blocks[1].split("\n```")[0])
        payload = {
            "batch": sample["batch"], "base": sample["base"], "context_sha256": sample["context_sha256"],
            "items": [{"pr": d["pr"], "head": d["head"]} for d in sample["decisions"]],
        }
        parsed = parse_merge_review("```merge-review\n" + json.dumps(sample) + "\n```", payload)
        self.assertEqual(parsed["outcome"], "decided")
        self.assertEqual(parsed["merge_order"], [8])
        self.assertEqual([d["route"] for d in parsed["decisions"]], ["auto_merge", "rework"])


if __name__ == "__main__":
    unittest.main()
