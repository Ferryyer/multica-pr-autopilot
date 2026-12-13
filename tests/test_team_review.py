import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch
from urllib.error import HTTPError
from uuid import uuid4

from relay import Relay
from team_review import GitHubRead, TeamReview, REVIEW, READY, review_result

REPO = "acme/web-app"
BASE, HEAD, NEXT = "a" * 40, "b" * 40, "c" * 40


class Native:
    def __init__(self, issue):
        self.issue = issue
        self.runs = []
        self.updates = []
        self.uncertain = False
        self.result_conflict = False
        self.comments = []
        self.workflow = "approved-workflow"
        self.delivery_status = READY
        self.issue_pages = {0: {"issues": [self.issue], "has_more": False}}
        self.timeline = []
        self.reject_assignees = set()

    def cli(self, noun, verb, *args):
        if (noun, verb, args[:1]) == ("project", "workflow", ("get",)):
            return {"workflow": {"id": self.workflow, "steps": [
                {"status_key": self.delivery_status, "handler": {"type": "agent", "id": "developer"}},
                {"status_key": REVIEW, "handler": {"type": "agent", "id": "reviewer"},
                 "next_status_key": "human_acceptance"},
                {"status_key": "human_acceptance", "handler": {"type": "none"}},
            ]}}
        if (noun, verb, args[:1]) == ("project", "resource", ("list",)):
            return [{"resource_type": "github_repo",
                     "resource_ref": {"url": "https://github.com/" + REPO, "ref": "main"}}]
        assert noun == "issue"
        if verb == "comment":
            assert args == ("list", self.issue["id"])
            return self.comments
        if verb == "timeline":
            assert args == (self.issue["id"], "--activity-only", "--action", "status_changed")
            return self.timeline
        return {
            "get": self.issue.copy(),
            "runs": self.runs,
            "list": self.issue_pages.get(int(args[-1]) if verb == "list" else 0),
            "pull-requests": {"pull_requests": [{"html_url": f"https://github.com/{REPO}/pull/5"}]},
        }[verb]

    def api(self, method, path, patch):
        assert method == "PUT" and path.endswith(self.issue["id"])
        assert patch["expected_revision"] == self.issue["revision"]
        if self.result_conflict:
            self.result_conflict = False
            self.issue["revision"] += 1
            raise HTTPError(path, 409, "revision conflict", None, None)
        if patch.get("assignee_id") in self.reject_assignees:
            raise HTTPError(path, 403, "assignee not allowed", None, None)
        self.issue["status"] = patch["status"]
        for key in ("assignee_type", "assignee_id"):
            if key in patch:
                self.issue[key] = patch[key]
        if patch["status"] == REVIEW:
            self.issue.update(assignee_type="agent", assignee_id="reviewer")
        self.issue["revision"] += 1
        self.updates.append(patch)
        if patch["status"] == REVIEW:
            self.runs.insert(0, {
                "id": str(uuid4()), "agent_id": "reviewer", "status": "queued",
                "handoff_note": patch["handoff_note"],
            })
        if self.uncertain:
            self.uncertain = False
            raise TimeoutError("response lost")


class Tests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.issue = {
            "id": str(uuid4()), "status": READY, "workspace_id": "team", "project_id": "project",
            "identifier": "TASK-5", "revision": 1, "assignee_type": "agent", "assignee_id": "developer",
            "title": "Review task", "description": "Verify acceptance criteria",
        }
        self.native = Native(self.issue)
        self.head, self.draft, self.checks = HEAD, False, "success"
        self.base_ref, self.base, self.candidate_workflow = "main", BASE, BASE
        self.relay = Relay({
            "database": str(Path(temp.name) / "db"), "workspace_id": "team", "rules": [],
            "team_review": {"reviewer": "reviewer", "workflow": "approved-workflow", "pass_status": "human_acceptance", "mirror_root": temp.name, "projects": {"project": {
                "developer": "developer", "repository": REPO, "branch": "main",
                "checks": [{"app": "github-actions", "name": "ci", "workflow": ".github/workflows/ci.yml"}],
            }}},
        }, self.native)
        self.gate = TeamReview(self.relay, self.github, lambda *_: "/trusted/snapshot.git")

    def delivery(self, **extra):
        body = {"issue": self.issue["id"], "repository": REPO, "pr": 5, "ready": True, "head": self.head, **extra}
        return {"agent_id": "developer", "status": "completed", "kind": "direct",
                "issue_id": self.issue["id"], "workspace_id": "team",
                "result": {"output": "```pr-delivery\n" + json.dumps(body) + "\n```"}}

    def github(self, route, paginate=False):
        if "/pulls/" in route:
            return {"state": "open", "draft": self.draft, "number": 5, "body": "Closes TASK-5",
                    "base": {"sha": self.base, "repo": {"full_name": REPO}, "ref": self.base_ref},
                    "head": {"sha": self.head, "repo": {"full_name": REPO}, "ref": "feature/delivery"}}
        if "/git/ref/heads/" in route:
            self.assertTrue(route.endswith("/main"))
            return {"object": {"sha": BASE}}
        if "/check-runs?" in route:
            return [{"total_count": int(bool(self.checks)), "check_runs": [] if not self.checks else [{
                "id": 1, "head_sha": self.head, "app": {"slug": "github-actions"},
                "name": "ci", "status": "completed", "conclusion": self.checks,
                "pull_requests": [{"number": 5, "head": {"sha": self.head}}],
                "details_url": f"https://github.com/{REPO}/actions/runs/3/job/1",
            }]}]
        if "/actions/runs/" in route:
            return {"id": 3, "run_attempt": 2, "head_sha": self.head, "path": ".github/workflows/ci.yml",
                    "event": "pull_request", "status": "completed", "conclusion": self.checks,
                    "pull_requests": [{"number": 5, "base": {"ref": self.base_ref, "sha": self.base},
                                       "head": {"sha": self.head}}]}
        if "/actions/jobs/" in route:
            return {"id": 1, "name": "ci", "run_id": 3, "run_attempt": 2, "head_sha": self.head,
                    "status": "completed", "conclusion": self.checks,
                    "check_run_url": f"https://api.github.com/repos/{REPO}/check-runs/1"}
        if "/contents/.github/" in route:
            return {"type": "file", "sha": self.candidate_workflow if route.endswith(self.head) else BASE}
        project = self.gate.policy["projects"]["project"]
        policy_commit = BASE if project.get("review_all_bases") else self.base
        self.assertIn("REVIEW.md?ref=" + policy_commit, route)
        return {"type": "file", "content": base64.b64encode(b"Keep grade contracts").decode()}

    def report(self, outcome="pass", findings=None, resolved=None):
        run = self.native.runs[0]
        claim = json.loads(run["handoff_note"])
        value = {"outcome": outcome, "summary": "reviewed", "findings": findings or [], "resolved": resolved or [],
                 **{k: claim[k] for k in ("base", "head", "claim")}}
        run.update(status="completed", result={"output": "```pr-review\n" + json.dumps(value) + "\n```"})

    def skipped_review(self, **overrides):
        self.gate.policy["projects"]["project"]["recover_missing_handoff"] = True
        self.issue.update(status=REVIEW, assignee_id="reviewer")
        value = {"outcome": "awaiting_verification", "claim": None, "base": None, "head": None}
        self.native.runs.insert(0, {
            "id": str(uuid4()), "agent_id": "reviewer", "status": "completed", "kind": "direct",
            "workspace_id": "team", "issue_id": self.issue["id"], "handoff_note": None,
            "result": {"output": "```pr-review\n" + json.dumps(value) + "\n```"}, **overrides,
        })

    def test_skipped_review_returns_to_delivery_then_resumes_formal_review(self):
        self.skipped_review()
        self.native.uncertain = True
        self.gate.tick()
        self.gate.tick()
        self.assertEqual(len(self.native.updates), 1)
        handoff = self.native.updates[0]
        self.assertEqual((handoff["status"], handoff["assignee_id"], handoff["suppress_run"]),
                         (READY, "developer", False))
        self.assertIn("Closes TASK-5", handoff["handoff_note"])

        # A second skip without a formal dispatch cannot create an automatic loop.
        self.skipped_review()
        self.gate.tick()
        self.assertEqual(len(self.native.updates), 1)

        self.issue.update(status=READY, assignee_id="developer")
        self.native.runs.insert(0, {**self.delivery(), "id": "recovered-developer"})
        self.gate.tick()
        self.assertEqual(self.issue["status"], REVIEW)
        self.assertEqual(json.loads(self.native.runs[0]["handoff_note"])["head"], HEAD)

    def test_skipped_review_reuses_ready_receipt_and_dispatches_in_same_tick(self):
        project = self.gate.policy["projects"]["project"]
        project["require_branch_receipt"] = True
        run = {**self.delivery(base_ref="main", head_ref="feature/delivery"), "id": "ready", "kind": "comment"}
        self.native.runs.extend((self.follow_up(), run))
        self.skipped_review()

        with patch.object(self.gate, "materializer", wraps=self.gate.materializer) as mirror:
            self.gate.tick()
            mirror.assert_called_once()

        recovery, dispatch = self.native.updates
        self.assertEqual(recovery, {"status": READY, "expected_revision": 1, "suppress_run": True,
                                    "assignee_type": "agent", "assignee_id": "developer"})
        self.assertEqual((dispatch["status"], dispatch["expected_revision"]), (REVIEW, 2))
        claim = json.loads(dispatch["handoff_note"])
        self.assertEqual((claim["head"], claim["git_dir"]), (HEAD, "/trusted/snapshot.git"))
        self.assertTrue(Path(claim["context_file"]).is_file())
        self.assertEqual(self.recovery_modes(), ["reuse_delivery_receipt", "reuse_delivery_receipt"])

    def test_skipped_review_with_failed_ci_still_wakes_developer(self):
        self.native.runs.append({**self.delivery(), "id": "delivery"})
        self.checks = "failure"
        self.skipped_review()
        self.gate.tick()
        [recovery] = self.native.updates
        self.assertFalse(recovery["suppress_run"])
        self.assertIn("Closes TASK-5", recovery["handoff_note"])
        self.assertEqual(self.recovery_modes(), ["wake_developer", "wake_developer"])

    def test_skipped_review_wakes_developer_when_project_allows_unverified_review(self):
        self.gate.policy["projects"]["project"]["review_all_bases"] = True
        self.native.runs.append({**self.delivery(), "id": "delivery"})
        self.checks = None
        self.skipped_review()
        self.gate.tick()
        [recovery] = self.native.updates
        self.assertFalse(recovery["suppress_run"])
        self.assertEqual(self.issue["status"], READY)

    def test_unconfirmed_recovery_retries_same_revision_and_mode(self):
        self.native.runs.append({**self.delivery(), "id": "delivery"})
        self.skipped_review()
        with patch.object(self.native, "api", side_effect=TimeoutError("response lost")) as api:
            self.gate.tick()
            requested = api.call_args.args[2]

        self.checks = "failure"
        self.gate.tick()
        self.assertTrue(requested["suppress_run"])
        self.assertEqual(self.native.updates, [requested])
        self.assertEqual(self.recovery_modes(), ["reuse_delivery_receipt", "reuse_delivery_receipt"])

    def test_skipped_review_with_missing_pr_still_wakes_developer(self):
        self.native.runs.append({**self.delivery(), "id": "delivery"})
        self.skipped_review()
        with patch.object(self.gate, "gh", side_effect=subprocess.CalledProcessError(
                1, "gh", stderr="gh: Not Found (HTTP 404)\n")):
            self.gate.tick()
        [recovery] = self.native.updates
        self.assertFalse(recovery["suppress_run"])
        self.assertEqual(self.recovery_modes(), ["wake_developer", "wake_developer"])

    def test_skipped_review_with_a_claimed_head_still_wakes_developer(self):
        self.gate.consider(self.issue, self.deliver(HEAD, "first-delivery"))
        self.report()
        self.gate.tick()
        self.deliver(HEAD, "new-delivery")
        self.skipped_review()
        self.gate.tick()
        self.assertEqual([change["status"] for change in self.native.updates],
                         [REVIEW, "human_acceptance", READY])
        self.assertFalse(self.native.updates[-1]["suppress_run"])
        self.assertEqual(self.recovery_modes(), ["wake_developer", "wake_developer"])

    def test_skipped_review_can_reuse_fresh_delivery_after_inconclusive_review(self):
        self.gate.consider(self.issue, self.deliver(HEAD, "first-delivery"))
        self.report("awaiting_verification")
        self.gate.tick()
        self.deliver(HEAD, "new-delivery")
        self.skipped_review()
        self.gate.tick()
        self.assertEqual([change["status"] for change in self.native.updates], [REVIEW, "blocked", READY, REVIEW])
        self.assertTrue(self.native.updates[-2]["suppress_run"])

    def test_skipped_review_reuses_receipt_after_stale_base_review(self):
        self.deliver(HEAD, "delivery")
        self.gate.tick()
        self.report()
        self.base, self.checks = NEXT, "failure"
        self.gate.tick()
        self.assertEqual(self.issue["status"], READY)

        self.checks = "success"
        self.skipped_review()
        self.gate.tick()
        self.assertEqual([change["status"] for change in self.native.updates], [REVIEW, READY, READY, REVIEW])
        recovery, dispatch = self.native.updates[-2:]
        self.assertTrue(recovery["suppress_run"])
        self.assertNotIn("handoff_note", recovery)
        self.assertEqual(json.loads(dispatch["handoff_note"])["base"], NEXT)
        self.assertEqual(self.recovery_modes(), ["reuse_delivery_receipt", "reuse_delivery_receipt"])

    def recovery_modes(self):
        with self.relay.db() as db:
            return [json.loads(row[0])["mode"] for row in db.execute(
                "SELECT data FROM facts WHERE kind IN ('team_review.handoff_recovery_requested', "
                "'team_review.handoff_recovered') ORDER BY id")]

    def test_skip_recovery_requires_the_scoped_finished_reviewer_and_no_handoff(self):
        for denied in ({"status": "running"}, {"agent_id": "other"}, {"kind": "comment"},
                       {"workspace_id": "different"}, {"handoff_note": "formal"},
                       {"result": {"output": "plain comment"}}):
            self.skipped_review(**denied)
            self.gate.tick()
            self.assertFalse(self.native.updates)

    def test_custom_delivery_status_is_used_for_skip_recovery_and_normal_dispatch(self):
        status = self.native.delivery_status = "delivery_push"
        self.gate.policy["delivery_status"] = status
        self.gate = TeamReview(self.relay, self.github, lambda *_: "/trusted/snapshot.git")
        self.skipped_review()
        self.gate.tick()
        self.assertEqual(self.issue["status"], status)
        self.assertIn(status, self.native.updates[-1]["handoff_note"])
        self.issue["assignee_id"] = "developer"
        self.native.runs.insert(0, {**self.delivery(), "id": "custom-stage-delivery"})
        self.gate.tick()
        self.assertEqual(self.issue["status"], REVIEW)
        self.assertEqual(json.loads(self.native.runs[0]["handoff_note"])["head"], HEAD)

    def test_readme_only_receives_no_native_targets_only_with_verified_checks(self):
        original_github = self.github
        filenames = [("README.md", "modified")]

        def github(route, paginate=False):
            if "/compare/" in route:
                self.assertTrue(route.endswith(f"{BASE}...{HEAD}"))
                return {"files": [{"filename": name, "status": status} for name, status in filenames]}
            result = original_github(route, paginate)
            if "/pulls/" in route:
                result["changed_files"] = 1
            return result

        self.gate.gh = github
        project = self.gate.policy["projects"]["project"]
        project.update(review_all_bases=True, readme_only_docs=True, evidence_protocol={
            "version": "review-evidence/v1",
            "targets": [{"kind": "platform", "name": "Mac"}, {"kind": "account", "name": "Owner"}],
        })
        self.checks = None
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "waiting")
        filenames[:] = [("src/service.py", "modified")]
        self.assertFalse(self.gate.snapshot(project, 5, "TASK-5").get("readme_only"))
        filenames[:] = [("README.md", "modified")]
        self.checks = "success"
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        claim = json.loads(self.native.runs[0]["handoff_note"])
        self.assertEqual(claim["evidence_contract"]["targets"], [])
        self.assertTrue(claim["checks"])

    def test_partial_check_pages_cannot_dispatch_or_publish_partial_evidence(self):
        def github(route, paginate=False):
            result = self.github(route, paginate)
            if "/check-runs?" in route:
                result[0]["total_count"] = 101
            return result

        self.gate.gh = github
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "waiting")
        self.assertEqual(self.native.runs, [])
        with self.relay.db() as db:
            self.assertIsNone(db.execute("SELECT * FROM team_review_checks").fetchone())

    def test_successful_workflow_needs_the_reviewed_pr_and_base(self):
        project = self.gate.policy["projects"]["project"]
        link = {"number": 5, "head": {"sha": HEAD}, "base": {"ref": "main", "sha": BASE}}
        for links in ([], None, [dict(link, number=6)], [link, dict(link, number=6)],
                      [dict(link, head={"sha": NEXT})], [dict(link, base={"ref": "main", "sha": NEXT})],
                      [dict(link, base={"ref": "release", "sha": BASE})]):
            with self.subTest(links=links):
                def github(route, paginate=False, links=links):
                    result = self.github(route, paginate)
                    if "/actions/runs/" in route:
                        result["pull_requests"] = links
                    return result
                self.gate.gh = github
                self.assertIsNone(self.gate.snapshot(project, 5, "TASK-5"))
        self.assertEqual(self.native.updates, [])

    def test_workflow_uses_actual_pr_base_and_trusted_policy_branch(self):
        project = self.gate.policy["projects"]["project"]
        project["review_all_bases"] = True
        self.base_ref, self.base = "release", NEXT
        snap = self.gate.snapshot(project, 5, "TASK-5")
        self.assertEqual((snap["ci_status"], snap["base"], snap["policy"]), ("verified", NEXT, BASE))

    def test_workflow_job_must_refer_to_the_selected_check_and_current_attempt(self):
        project = self.gate.policy["projects"]["project"]
        for change in ({"id": 9}, {"id": True}, {"head_sha": NEXT}, {"name": "other"},
                       {"run_id": 4}, {"run_id": 3.0}, {"run_attempt": 1}, {"run_attempt": 2.0},
                       {"check_run_url": None}, {"status": "queued"}, {"conclusion": "failure"}):
            with self.subTest(change=change):
                def github(route, paginate=False, change=change):
                    result = self.github(route, paginate)
                    if "/actions/jobs/" in route:
                        result.update(change)
                    return result
                self.gate.gh = github
                self.assertIsNone(self.gate.snapshot(project, 5, "TASK-5"))

    def test_other_check_providers_do_not_need_actions_metadata(self):
        project = self.gate.policy["projects"]["project"]
        project["checks"] = [{"app": "other-provider", "name": "ci"}]

        def github(route, paginate=False):
            result = self.github(route, paginate)
            if "/check-runs?" in route:
                check = result[0]["check_runs"][0]
                check.update(app={"slug": "other-provider"}, details_url="https://example.invalid/ci")
                check.pop("pull_requests")
            return result

        self.gate.gh = github
        self.assertEqual(self.gate.snapshot(project, 5, "TASK-5")["checks"][0]["id"], 1)

    def test_two_jobs_share_one_verified_workflow_run_and_one_policy_comparison(self):
        project = self.gate.policy["projects"]["project"]
        project["checks"].append(dict(project["checks"][0], name="integration"))
        routes = []
        run = 3

        def github(route, paginate=False):
            routes.append(route)
            result = self.github(route, paginate)
            if "/check-runs?" in route:
                checks = result[0]["check_runs"]
                result[0]["total_count"] += 1
                checks.append(dict(checks[0], name="integration", id=2,
                                   details_url=f"https://github.com/{REPO}/actions/runs/{run}/job/8"))
            elif route.endswith("/jobs/8"):
                result.update(id=8, name="integration", check_run_url=f"https://api.github.com/repos/{REPO}/check-runs/2")
            return result

        self.gate.gh = github
        snap = self.gate.snapshot(project, 5, "TASK-5")
        self.assertEqual([c["id"] for c in snap["checks"]], [1, 2])
        self.assertEqual(sum("/actions/runs/" in route for route in routes), 1)
        self.assertEqual(sum("/contents/.github/" in route for route in routes), 2)
        run = 4
        self.assertIsNone(self.gate.snapshot(project, 5, "TASK-5"))

    def test_ready_exact_head_and_checks(self):
        self.draft = True
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "waiting")
        self.draft = False
        for check in (None, "failure", "skipped"):
            self.checks = check
            self.assertEqual(self.gate.consider(self.issue, self.delivery()), "waiting")
        self.checks = "success"
        self.assertEqual(self.gate.consider(self.issue, self.delivery(head=NEXT)), "waiting")
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        self.assertEqual(len(self.native.runs), 1)
        self.issue.update(status=READY, assignee_id="developer")
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "already_claimed")
        self.assertEqual(len(self.native.runs), 1)
        self.checks = "failure"
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "waiting")
        self.assertEqual(len(self.native.runs), 1)
        with self.relay.db() as db:
            evidence = json.loads(db.execute("SELECT checks FROM team_review_checks").fetchone()[0])
        self.assertEqual(evidence[0]["conclusion"], "failure")

    def test_branch_receipt_is_optional_for_legacy_projects(self):
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")

    def test_required_branch_receipt_matches_actual_pr_not_policy_branch(self):
        self.gate.policy["require_branch_receipt"] = True
        self.gate.policy["projects"]["project"]["review_all_bases"] = True
        self.base_ref = "develop"
        for fields in ({}, {"base_ref": "develop"}, {"base_ref": "", "head_ref": "feature/delivery"},
                       {"base_ref": 42, "head_ref": "feature/delivery"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.gate.consider(self.issue, self.delivery(**fields)), "ignored")
        for fields in ({"base_ref": "main", "head_ref": "feature/delivery"},
                       {"base_ref": "develop", "head_ref": "other"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.gate.consider(self.issue, self.delivery(**fields)), "waiting")
        self.assertFalse(self.native.updates)
        self.assertEqual(self.gate.consider(self.issue, self.delivery(
            base_ref="develop", head_ref="feature/delivery")), "handed_off")

    def test_project_can_override_branch_receipt_policy(self):
        self.gate.policy["require_branch_receipt"] = True
        self.gate.policy["projects"]["project"]["require_branch_receipt"] = False
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")

    def follow_up(self, run_id="follow-up"):
        return {**self.delivery(), "kind": "comment", "id": run_id, "result": {"output": "Answered a question"}}

    def test_completed_comment_run_can_deliver(self):
        self.assertEqual(self.gate.consider(self.issue, {**self.delivery(), "kind": "comment"}), "handed_off")

    def test_scan_finds_comment_receipt_behind_follow_up_and_ignores_other_runs(self):
        receipt = {**self.delivery(), "kind": "comment", "id": "comment-delivery"}
        self.native.runs = [
            self.follow_up(),
            {**self.follow_up("cancelled"), "status": "cancelled"},
            {**self.follow_up("unscoped"), "workspace_id": "elsewhere", "status": "running"},
            receipt,
        ]
        self.gate.tick()
        self.assertEqual(self.issue["status"], REVIEW)
        with self.relay.db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM facts WHERE kind='team_review.delivery_receipt_missing'").fetchone())

    def test_scan_waits_for_active_developer_even_behind_ready_receipt(self):
        self.native.runs = [{**self.delivery(), "id": "ready"}, {**self.follow_up(), "status": "queued"}]
        self.gate.tick()
        self.assertFalse(self.native.updates)
        self.native.runs[1]["status"] = "completed"
        self.gate.tick()
        self.assertEqual(self.issue["status"], REVIEW)

    def test_dispatch_waits_when_developer_starts_during_preparation(self):
        self.native.runs.append({**self.delivery(), "id": "ready"})
        follow_up = {**self.follow_up(), "status": "running"}

        def materialize(*_):
            self.native.runs.insert(0, follow_up)
            return "/trusted/snapshot.git"

        with patch.object(self.gate, "materializer", side_effect=materialize):
            self.gate.tick()
        self.assertFalse(self.native.updates)
        follow_up["status"] = "completed"
        self.gate.tick()
        self.assertEqual(self.issue["status"], REVIEW)

    def test_scan_retries_receipt_after_explicit_dispatch_revision_conflict(self):
        self.native.runs.append({**self.delivery(), "id": "ready"})
        self.native.result_conflict = True
        self.gate.tick()
        self.assertFalse(self.native.updates)
        self.gate.tick()
        self.assertEqual(self.issue["status"], REVIEW)
        self.assertEqual(len(self.native.updates), 1)

    def test_tick_redispatches_same_receipt_once_after_base_advances(self):
        self.deliver(HEAD, "delivery")
        self.gate.tick()
        self.report()
        self.base = NEXT
        self.gate.tick()
        self.gate.tick()

        self.assertEqual([change["status"] for change in self.native.updates], [REVIEW, READY, REVIEW])
        first, returned, second = self.native.updates
        self.assertTrue(returned["suppress_run"])
        original = json.loads(first["handoff_note"])
        retry = json.loads(second["handoff_note"])
        self.assertNotEqual(original["claim"], retry["claim"])
        self.assertEqual((retry["base"], retry["head"]), (NEXT, HEAD))
        self.assertIn("delivery", retry["prior_runs"])
        with self.relay.db() as db:
            states = [row[0] for row in db.execute("SELECT state FROM team_review ORDER BY rowid")]
        self.assertEqual(states, ["stale", "running"])

    def test_tick_redispatches_same_receipt_once_after_scope_retires(self):
        self.deliver(HEAD, "delivery")
        self.gate.tick()
        self.report()
        self.issue.update(description="Updated acceptance criteria", revision=self.issue["revision"] + 1)
        self.gate.tick()
        self.gate.tick()

        self.assertEqual([change["status"] for change in self.native.updates], [REVIEW, READY, REVIEW])
        first, returned, second = self.native.updates
        self.assertTrue(returned["suppress_run"])
        original = json.loads(first["handoff_note"])
        retry = json.loads(second["handoff_note"])
        self.assertNotEqual(original["claim"], retry["claim"])
        self.assertEqual((retry["base"], retry["head"]), (BASE, HEAD))
        self.assertIn("delivery", retry["prior_runs"])
        context = json.loads(Path(retry["context_file"]).read_bytes())
        self.assertEqual(context["issue"]["description"], self.issue["description"])

    def test_scan_does_not_cross_rework_boundary_for_a_previously_unclaimed_head(self):
        self.deliver(HEAD, "old-receipt")
        self.review_cycle("a", heads=1)
        self.head = HEAD
        self.native.runs.insert(0, self.follow_up())
        self.gate.tick()
        self.assertEqual([change["status"] for change in self.native.updates], [REVIEW, READY])

    def test_scan_and_recovery_do_not_reuse_receipt_from_before_handback(self):
        self.deliver(HEAD, "old-receipt")
        self.review_cycle("a")
        self.head = HEAD
        self.issue.update(status=READY, assignee_type="agent", assignee_id="developer")
        self.native.runs.insert(0, self.follow_up())
        self.gate.tick()
        self.assertEqual(len(self.native.updates), 6)
        self.skipped_review()
        self.gate.tick()
        self.assertEqual(len(self.native.updates), 7)
        self.assertEqual(self.issue["status"], READY)
        self.assertFalse(self.native.updates[-1]["suppress_run"])

    def test_missing_delivery_receipt_records_once_per_issue_and_run_across_restart(self):
        self.issue["status"] = self.native.delivery_status = "pushing"
        self.gate.policy["delivery_status"] = "pushing"
        run = {**self.delivery(), "id": "developer-run", "result": {"output": "Completed without receipt"}}
        self.native.runs.append(run)
        self.gate = TeamReview(self.relay, self.github)
        self.gate.tick()
        self.gate = TeamReview(self.relay, self.github)
        self.gate.tick()
        # A new run gets its own diagnostic, even if its output is identical.
        self.native.runs.insert(0, {**run, "id": "next-run"})
        self.gate.tick()
        self.gate.tick()
        with self.relay.db() as db:
            rows = db.execute("SELECT job,data FROM facts WHERE kind='team_review.delivery_receipt_missing'").fetchall()
        self.assertEqual([(r["job"], json.loads(r["data"])) for r in rows], [
            (self.issue["id"], {"run_id": run_id, "reason": "missing_or_malformed_block"})
            for run_id in ("developer-run", "next-run")])
        self.assertFalse(self.native.updates)

    def test_invalid_receipt_diagnostics_are_bounded_and_idempotent(self):
        cases = [
            ("no output", {"output": None}, {}, "missing_or_malformed_block"),
            ("bad json", {"output": "```pr-delivery\n{\n```"}, {}, "missing_or_malformed_block"),
            ("two blocks", {"output": self.delivery()["result"]["output"] * 2}, {}, "missing_or_malformed_block"),
            ("wrong issue", None, {"issue": "other"}, "invalid_delivery_fields"),
            ("wrong repo", None, {"repository": "other/repo"}, "invalid_delivery_fields"),
            ("bad head", None, {"head": "bad"}, "invalid_delivery_fields"),
            ("not ready", None, {"ready": False}, "invalid_delivery_fields"),
            ("no branches", None, {}, "missing_branch_refs"),
            ("wrong branch", None, {"base_ref": "main", "head_ref": "other"}, "branch_refs_mismatch"),
        ]
        self.gate.policy["projects"]["project"]["require_branch_receipt"] = True
        for run_id, result, fields, reason in cases:
            run = {**self.delivery(**fields), "id": run_id}
            if result is not None:
                run["result"] = result
            for _ in range(2):
                self.gate.consider(self.issue, run)
            with self.relay.db() as db:
                rows = db.execute("SELECT data FROM facts WHERE kind='team_review.delivery_receipt_missing'").fetchall()
            self.assertEqual(json.loads(rows[-1]["data"]), {"run_id": run_id, "reason": reason})
        self.assertEqual(len(rows), len(cases))
        self.assertFalse(self.native.updates)

    def test_missing_receipt_diagnostics_only_for_latest_scoped_completed_developer(self):
        invalid = {**self.delivery(), "id": "old-run", "result": {"output": "No receipt"}}
        for override in ({"status": "running"}, {"kind": "subagent"}, {"agent_id": "other"},
                         {"workspace_id": "other"}, {"issue_id": "other"}):
            self.gate.consider(self.issue, {**invalid, **override})
        for override in ({"status": REVIEW}, {"project_id": "other"}, {"workspace_id": "other"},
                         {"assignee_id": "other"}):
            self.gate.consider({**self.issue, **override}, invalid)
        self.native.runs = [{**self.delivery(), "id": "new-run", "status": "running"}, invalid]
        self.gate.tick()
        with self.relay.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM facts").fetchone()[0], 0)
        self.assertFalse(self.native.updates)

    def test_missing_receipt_concurrent_observers_share_one_fact(self):
        run = {**self.delivery(), "id": "concurrent-run", "result": {"output": "No receipt"}}
        other_gate = TeamReview(self.relay, self.github)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda gate: gate.consider(self.issue, run), [self.gate, other_gate]))
        self.assertEqual(results, ["ignored", "ignored"])
        with self.relay.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM facts WHERE kind=?",
                                        ("team_review.delivery_receipt_missing",)).fetchone()[0], 1)

    def test_tick_reads_the_live_paginated_response(self):
        self.native.issue_pages = {
            0: {"issues": [{"id": "non-project"}], "has_more": True},
            1: {"issues": [self.issue], "has_more": False},
        }
        self.native.runs.append(self.delivery())
        self.native.runs[0]["id"] = "dev-run"
        self.gate.tick()
        self.assertEqual(self.issue["status"], REVIEW)
        self.assertEqual([u["status"] for u in self.native.updates], [REVIEW])

    def test_development_base_without_ci_uses_trusted_policy(self):
        self.gate.policy["projects"]["project"]["review_all_bases"] = True
        self.base_ref, self.base, self.checks = "codex/development", "d" * 40, None
        fetched = []
        self.gate.materializer = lambda path, claim, branch: fetched.append(claim.copy()) or "/trusted/snapshot.git"
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        claim = json.loads(self.native.runs[0]["handoff_note"])
        self.assertEqual((claim["base_ref"], claim["base"], claim["policy"]), (self.base_ref, self.base, BASE))
        self.assertEqual(fetched[0]["base_ref"], self.base_ref)
        context = json.loads(Path(claim["context_file"]).read_bytes())
        self.assertEqual((context["ci_status"], context["checks"]), ("unverified", []))
        self.report()
        self.gate.tick()
        self.assertEqual(self.issue["status"], "human_acceptance")

    def test_changed_ci_workflow_is_reviewable_but_not_trusted_evidence(self):
        self.gate.policy["projects"]["project"]["review_all_bases"] = True
        self.candidate_workflow = NEXT
        snapshot = self.gate.snapshot(self.gate.policy["projects"]["project"], 5, "TASK-5")
        self.assertEqual((snapshot["ci_status"], snapshot["checks"]), ("unverified", []))

    def test_retargeting_same_head_discards_old_result_and_dispatches_once(self):
        self.gate.policy["projects"]["project"]["review_all_bases"] = True
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        self.report()
        self.base_ref = "develop"  # The two branches can point at the same commit.
        self.gate.tick()
        self.assertEqual(self.issue["status"], READY)
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        self.assertEqual(len(self.native.runs), 2)
        self.report()
        self.gate.tick()
        with self.relay.db() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT base_ref,state FROM team_review ORDER BY rowid")],
                             [("main", "stale"), ("develop", "complete")])

    def test_offline_context_pins_discussion_and_checked_head(self):
        self.native.comments = [{"id": "comment", "issue_id": self.issue["id"], "author_type": "member",
                                 "content": "Clarified acceptance criteria"}]
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        claim = json.loads(self.native.runs[0]["handoff_note"])
        path = Path(claim["context_file"])
        context = json.loads(path.read_bytes())
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), claim["context_sha256"])
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertEqual(context["issue"]["description"], self.issue["description"])
        self.assertEqual(context["comments"][0]["content"], "Clarified acceptance criteria")
        self.assertEqual(context["checks"][0]["head_sha"], HEAD)
        self.assertEqual(context["checks"][0]["conclusion"], "success")

    def test_pending_pr_preview_is_pinned_inside_review_context(self):
        self.gate.policy["projects"]["project"]["check_older_prs"] = True
        evidence = {"status": "checked", "base": BASE, "head": HEAD, "older_prs": [
            {"pr": 4, "status": "conflict", "additional_paths": ["shared.txt"]},
        ]}
        with patch("team_review.pr_conflicts.review_context", return_value=evidence) as collect:
            self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
            self.assertEqual(collect.call_args[0][1]["head"], HEAD)
        claim = json.loads(self.native.runs[0]["handoff_note"])
        frozen = Path(claim["context_file"]).read_bytes()
        self.assertEqual(hashlib.sha256(frozen).hexdigest(), claim["context_sha256"])
        self.assertEqual(json.loads(frozen)["older_open_pr_review"], evidence)

    def test_workflow_drift_prevents_claim_and_issue_move_prevents_result(self):
        self.native.workflow = "other-workflow"
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "waiting_for_project_binding")
        self.assertEqual(self.native.updates, [])
        self.native.workflow = "approved-workflow"
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        self.report()
        self.issue["project_id"] = "another"
        self.gate.tick()
        self.assertEqual(len(self.native.updates), 1)
        self.assertEqual(self.issue["status"], REVIEW)

    def test_only_top_level_completed_run_or_standalone_child(self):
        for override in ({"status": "running"}, {"kind": "subagent"}, {"issue_id": "other"}, {"agent_id": "another"}):
            self.assertEqual(self.gate.consider(self.issue, {**self.delivery(), **override}), "ignored")
        self.issue["parent_issue_id"] = str(uuid4())
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "ignored")
        self.assertEqual(self.native.runs, [])
        self.assertEqual(self.gate.consider(self.issue, self.delivery(standalone=True)), "handed_off")

    def test_lost_write_is_reconciled_and_result_cannot_race_new_head(self):
        self.native.uncertain = True
        with self.assertRaises(TimeoutError):
            self.gate.consider(self.issue, self.delivery())
        self.gate.tick()
        self.assertEqual(len(self.native.runs), 1)
        self.report()
        self.head = NEXT
        self.gate.tick()
        self.assertEqual(self.issue["status"], READY)
        self.assertNotIn("human_acceptance", [p["status"] for p in self.native.updates])

    def test_result_intent_recovers_revision_conflict_only_once(self):
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        self.issue["assignee_id"] = "reviewer"
        finding = {"id": "f1", "path": "fixture.py", "line": 1, "severity": "P1",
                   "trigger": "expected input", "actual": "actual result", "expected": "expected result",
                   "evidence": "fixture.py:1", "blocking": True, "locally_fixable": True}
        self.report("rework", [finding])
        self.native.result_conflict = True
        self.gate.tick()
        self.assertEqual(self.issue["status"], REVIEW)
        self.gate.tick()
        self.gate.tick()
        self.assertEqual([update["status"] for update in self.native.updates], [REVIEW, READY])
        self.assertEqual(self.native.updates[-1]["assignee_id"], "developer")
        self.assertFalse(self.native.updates[-1]["suppress_run"])

    def test_result_intent_reads_back_lost_response_without_double_dispatch(self):
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        self.issue["assignee_id"] = "reviewer"
        self.report()
        self.native.uncertain = True
        self.gate.tick()
        self.gate.tick()
        self.assertEqual([update["status"] for update in self.native.updates], [REVIEW, "human_acceptance"])
        with self.relay.db() as db:
            self.assertEqual(db.execute("SELECT state FROM team_review").fetchone()[0], "complete")

    def test_valid_pass_and_three_attempts_cap(self):
        finding = {"id": "f1", "path": "grade.py", "line": 2, "severity": "P1", "trigger": "missing grade",
                   "actual": "zero", "expected": "ungraded", "evidence": "grade.py:2", "blocking": True,
                   "locally_fixable": True}
        for i in range(3):
            self.head = str(i + 1) * 40
            self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
            self.report("rework", [finding])
            self.gate.tick()
            self.assertEqual(self.issue["status"], READY if i < 2 else "blocked")
        self.assertEqual(sum(p.get("assignee_id") == "developer" for p in self.native.updates), 2)

    FINDING = {"id": "f1", "path": "grade.py", "line": 2, "severity": "P1", "trigger": "missing grade",
               "actual": "zero", "expected": "ungraded", "evidence": "grade.py:2", "blocking": True,
               "locally_fixable": True}

    def pushed(self, actor_type, actor_id, at, to=READY):
        self.native.timeline.append({"action": "status_changed", "actor_type": actor_type, "actor_id": actor_id,
                                     "created_at": at, "details": {"from": "in_progress", "to": to}})

    def deliver(self, head, run_id):
        """The developer pushes `head`; its native run is visible to later claims."""
        self.head = head
        self.issue.update(status=READY, assignee_type="agent", assignee_id="developer")
        run = {**self.delivery(), "id": run_id}
        self.native.runs.insert(0, run)
        return run

    def review_cycle(self, prefix, heads=3):
        for i in range(heads):
            run = self.deliver(prefix + str(i) * 39, f"{prefix}-delivery-{i}")
            self.assertEqual(self.gate.consider(self.issue, run), "handed_off")
            self.report("rework", [self.FINDING])
            self.gate.tick()

    def test_third_rework_hands_back_to_the_bot_that_pushed_into_delivery(self):
        self.gate.policy["owner"] = "owner"
        self.pushed("member", "colleague", "2026-11-25T08:00:00Z", to="in_progress")
        self.pushed("agent", "personal-bot", "2026-11-25T11:44:00Z")
        self.pushed("member", "owner", "2026-11-25T12:59:00Z")       # controller writes
        self.pushed("agent", "developer", "2026-11-25T13:30:00Z")    # pipeline itself
        self.review_cycle("a")
        statuses = [(p["status"], p.get("assignee_id")) for p in self.native.updates]
        self.assertEqual(statuses[1::2], [(READY, "developer"), (READY, "developer"), ("blocked", "personal-bot")])
        handback = self.native.updates[-1]
        self.assertEqual((handback["assignee_type"], handback["suppress_run"]), ("agent", False))
        self.assertIn("grade.py:2", handback["handoff_note"])
        self.assertIn("推送中", handback["handoff_note"])
        with self.relay.db() as db:
            result = json.loads(db.execute("SELECT result FROM team_review ORDER BY rowid DESC").fetchone()[0])
            facts = [r[0] for r in db.execute("SELECT kind FROM facts")]
        self.assertEqual((result["outcome"], result["handback_to"]), ("handback", {"type": "agent", "id": "personal-bot"}))
        self.assertIn("team_review.handed_back", facts)

    def test_push_back_after_handback_starts_a_fresh_two_round_cycle(self):
        self.pushed("agent", "personal-bot", "2026-11-25T11:44:00Z")
        self.review_cycle("a")
        self.assertEqual(self.issue["assignee_id"], "personal-bot")
        # The bot pushes back; the old delivery receipt must not reopen review by itself.
        self.issue.update(status=READY, assignee_type="agent", assignee_id="developer")
        stale = next(r for r in self.native.runs if r["id"] == "a-delivery-2")
        self.assertEqual(self.gate.consider(self.issue, stale), "waiting_for_new_delivery")
        # A fresh delivery run may re-review even the same head; previous blockers carry over.
        run = self.deliver(self.head, "b-delivery-0")
        self.assertEqual(self.gate.consider(self.issue, run), "handed_off")
        claim = json.loads(self.native.runs[0]["handoff_note"])
        self.assertEqual((claim["reworks"], claim["previous"]), (0, [self.FINDING]))
        self.report("rework", [self.FINDING])
        self.gate.tick()
        self.assertEqual((self.issue["status"], self.issue["assignee_id"]), (READY, "developer"))
        self.review_cycle("c", heads=2)
        self.assertEqual((self.issue["status"], self.issue["assignee_id"]), ("blocked", "personal-bot"))
        self.assertEqual(sum(p.get("assignee_id") == "personal-bot" for p in self.native.updates), 2)

    def test_handback_targets_the_tasks_bot_never_a_person(self):
        self.gate.policy["owner"] = "owner"
        self.gate.policy["handback_status"] = "unstarted_2"   # the workflow's 进行中 column
        self.pushed("agent", "bot-of-task", "2026-11-25T10:00:00Z")
        self.pushed("member", "colleague", "2026-11-25T11:44:00Z")  # people are skipped
        self.review_cycle("a")
        self.assertEqual((self.issue["status"], self.issue["assignee_type"], self.issue["assignee_id"]),
                         ("unstarted_2", "agent", "bot-of-task"))
        self.assertFalse(self.native.updates[-1]["suppress_run"])

    def test_without_pushing_bot_the_tasks_last_bot_run_receives_handback(self):
        self.gate.policy["owner"] = "owner"
        self.pushed("member", "colleague", "2026-11-25T11:44:00Z")
        self.native.runs.append({"id": "helper-run", "agent_id": "helper-bot", "created_at": "2026-11-25T09:00:00Z"})
        self.review_cycle("a")
        self.assertEqual(self.native.updates[-1]["assignee_id"], "helper-bot")

    def test_without_any_task_bot_handback_falls_back_to_owner(self):
        self.gate.policy["owner"] = "owner"
        self.pushed("member", "owner", "2026-11-25T11:44:00Z")
        self.review_cycle("a")
        self.assertEqual((self.issue["status"], self.issue["assignee_id"]), ("blocked", "owner"))

    def test_unverified_review_can_retry_same_head_only_after_a_new_delivery(self):
        first = self.deliver("1" * 40, "rework-delivery")
        self.assertEqual(self.gate.consider(self.issue, first), "handed_off")
        self.report("rework", [self.FINDING])
        self.gate.tick()
        run = self.deliver(HEAD, "first-delivery")
        self.assertEqual(self.gate.consider(self.issue, run), "handed_off")
        self.report("awaiting_verification")
        self.gate.tick()
        self.assertEqual(self.issue["status"], "blocked")
        self.issue.update(status=READY, assignee_type="agent", assignee_id="developer")
        self.assertEqual(self.gate.consider(self.issue, run), "already_claimed")
        retry = self.deliver(HEAD, "second-delivery")
        self.assertEqual(self.gate.consider(self.issue, retry), "handed_off")
        claim = json.loads(self.native.runs[0]["handoff_note"])
        # The unverified review neither counts as rework nor clears the open blocker.
        self.assertEqual((claim["reworks"], claim["previous"]), (1, [self.FINDING]))

    def test_drag_merge_return_to_delivery_allows_same_head_rereview_after_new_delivery(self):
        run = self.deliver(HEAD, "initial-delivery")
        self.assertEqual(self.gate.consider(self.issue, run), "handed_off")
        first_claim = json.loads(self.native.runs[0]["handoff_note"])["claim"]
        self.report("pass")
        self.gate.tick()
        self.assertEqual(self.issue["status"], "human_acceptance")
        with self.relay.db() as db:
            self.relay.fact(db, "approved_merge.drag_returned_to_delivery", self.issue["id"],
                            {"claim": first_claim, "reason": "所需 CI 检查未全部通过", "target": READY})
        self.issue.update(status=READY, assignee_type="agent", assignee_id="developer")
        # Old delivery run cannot re-dispatch; a new delivery run after fixing CI can, once.
        self.assertEqual(self.gate.consider(self.issue, run), "already_claimed")
        rerun = self.deliver(HEAD, "post-bounce-delivery")
        self.assertEqual(self.gate.consider(self.issue, rerun), "handed_off")
        second_claim = json.loads(self.native.runs[0]["handoff_note"])["claim"]
        self.assertNotEqual(second_claim, first_claim)
        self.report("pass")
        self.gate.tick()
        self.issue.update(status=READY, assignee_type="agent", assignee_id="developer")
        self.assertEqual(self.gate.consider(self.issue, rerun), "already_claimed")

    def test_rejected_pusher_assignment_falls_back_to_owner_on_next_tick(self):
        self.gate.policy["owner"] = "owner"
        self.native.reject_assignees = {"personal-bot"}
        self.pushed("agent", "personal-bot", "2026-11-25T11:44:00Z")
        self.review_cycle("a")
        self.assertEqual(self.issue["status"], REVIEW)
        self.gate.tick()
        self.assertEqual((self.issue["status"], self.issue["assignee_id"]), ("blocked", "owner"))
        with self.relay.db() as db:
            row = db.execute("SELECT state, result FROM team_review ORDER BY rowid DESC").fetchone()
        self.assertEqual(row[0], "complete")
        self.assertEqual(json.loads(row[1])["handback_rejected"], {"type": "agent", "id": "personal-bot"})

    def test_preupgrade_rework_limit_stop_is_a_handback_boundary_but_reviewer_owner_is_not(self):
        self.review_cycle("a")
        with self.relay.db() as db:   # Rewrite the last result as an old controller stored it.
            rowid, result = db.execute("SELECT rowid, result FROM team_review ORDER BY rowid DESC").fetchone()
            legacy = {**json.loads(result), "outcome": "owner"}
            legacy.pop("handback_to")
            db.execute("UPDATE team_review SET result=? WHERE rowid=?", (json.dumps(legacy), rowid))
        run = self.deliver("e" * 40, "after-legacy-stop")
        self.assertEqual(self.gate.consider(self.issue, run), "handed_off")
        self.assertEqual(json.loads(self.native.runs[0]["handoff_note"])["reworks"], 0)
        self.report("owner", [{**self.FINDING, "locally_fixable": False}])
        self.gate.tick()
        self.assertEqual(self.gate.consider(self.issue, self.deliver("f" * 40, "after-owner")), "owner_required")

    def test_reviewer_cannot_claim_the_controller_handback_outcome(self):
        claim = {"base": BASE, "head": HEAD, "claim": "x", "previous": []}
        value = {**claim, "outcome": "handback", "summary": "skip", "findings": [], "resolved": []}
        value.pop("previous")
        with self.assertRaises(ValueError):
            review_result(value, claim)

    def test_old_blocker_requires_positive_resolution(self):
        claim = {"base": BASE, "head": HEAD, "claim": "x", "previous": [{"id": "old", "blocking": True}]}
        value = {k: claim[k] for k in ("base", "head", "claim")}
        value.update(outcome="pass", summary="passed", findings=[], resolved=[])
        with self.assertRaises(ValueError):
            review_result(value, claim)
        value["resolved"] = [{"id": "old", "evidence": "verified on pinned head"}]
        self.assertEqual(review_result(value, claim)["outcome"], "pass")


class GitHubReadTests(unittest.TestCase):
    def test_transient_get_failures_retry_twice_with_short_backoff(self):
        for failure in (
                subprocess.TimeoutExpired(["gh"], 45),
                subprocess.CalledProcessError(1, ["gh"], stderr="TLS handshake timeout"),
                subprocess.CalledProcessError(1, ["gh"], stderr=b"read: connection reset by peer")):
            with self.subTest(failure=failure), patch("team_review.time.sleep") as sleep, patch(
                    "team_review.subprocess.check_output", side_effect=[failure, failure, '[[]]']) as run:
                self.assertEqual(GitHubRead()("repos/owner/repo/pulls/1/files", paginate=True), [[]])
                self.assertEqual(run.call_count, 3)
                self.assertEqual(sleep.call_args_list, [call(0.5), call(1.0)])
                args = run.call_args.args[0]
                self.assertEqual(args[args.index("--method") + 1], "GET")
                self.assertEqual(args[-2:], ["--paginate", "--slurp"])

    def test_persistent_network_failure_is_bounded_and_propagated(self):
        failure = subprocess.CalledProcessError(1, ["gh"], stderr="TLS handshake timeout")
        with patch("team_review.time.sleep") as sleep, patch(
                "team_review.subprocess.check_output", side_effect=failure) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                GitHubRead()("repos/owner/repo/pulls/1")
        self.assertEqual(run.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_auth_http_and_invalid_json_errors_are_not_retried(self):
        for stderr in ("HTTP 401: Bad credentials", "HTTP 403: rate limit", "HTTP 404: Not Found"):
            with self.subTest(stderr=stderr), patch("team_review.time.sleep") as sleep, patch(
                    "team_review.subprocess.check_output",
                    side_effect=subprocess.CalledProcessError(1, ["gh"], stderr=stderr)) as run:
                with self.assertRaises(subprocess.CalledProcessError):
                    GitHubRead()("repos/owner/repo/pulls/1")
                self.assertEqual(run.call_count, 1)
                sleep.assert_not_called()
        with patch("team_review.time.sleep") as sleep, patch(
                "team_review.subprocess.check_output", return_value="not JSON") as run:
            with self.assertRaises(ValueError):
                GitHubRead()("repos/owner/repo/pulls/1")
            self.assertEqual(run.call_count, 1)
            sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
