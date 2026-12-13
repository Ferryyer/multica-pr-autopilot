import copy
import hashlib
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from urllib.error import HTTPError

from approved_merge import ApprovedMerge, merge_pr
from relay import Relay
from team_review import TeamReview

ISSUE, REPO, TARGET = "issue", "owner/repo", "feature/destination"
BASE, HEAD, MERGED = "a" * 40, "b" * 40, "c" * 40


class Native:
    def __init__(self):
        self.issues = {}
        self.events = {}
        self.comments = {}
        self.writes = []
        self.pr_completion_disabled = True
        self.automation_writes = []
        self.added_comments = []
        self.suppressed_comments = []
        self.bounces = []
        self.delivery_returns = []
        self.put_conflict_once = False
        self.timeline_reads = 0

    def cli(self, *args):
        if args[:2] == ("issue", "pull-requests"):
            return {"auto_complete": {"issue_disabled": self.pr_completion_disabled}}
        if args[:2] == ("issue", "update"):
            assert args[3:] == ("--pr-auto-complete", "off", "--no-start")
            self.pr_completion_disabled = True
            self.issues[args[2]]["revision"] += 1
            self.automation_writes.append(args[2])
            return self.issues[args[2]].copy()
        if args[:3] == ("issue", "comment", "list"):
            return self.comments.get(args[3], [])
        if args[:3] == ("issue", "comment", "add"):
            assert args[4] == "--content"
            self.added_comments.append((args[3], args[5]))
            return {}
        if args[:2] == ("issue", "timeline"):
            self.timeline_reads += 1
            return self.events[args[2]]
        if args[:2] == ("issue", "list") and args[5] == "done":
            assert args[2:] == ("--project", "project", "--status", "done", "--limit", "100", "--offset", "0")
            return {"issues": [issue.copy() for issue in self.issues.values() if issue["status"] == "done"],
                    "has_more": False}
        if args[:2] == ("issue", "list"):
            assert args[2:] == ("--project", "project", "--status", "accept", "--limit", "100", "--offset", "0")
            return {"issues": [issue.copy() for issue in self.issues.values() if issue["status"] == "accept"],
                    "has_more": False}
        if args == ("project", "workflow", "get", "project"):
            return {"workflow": {"id": "workflow", "steps": [
                {"status_key": "pushing", "handler": {"type": "agent", "id": "developer"}},
                {"status_key": "in_review", "handler": {"type": "agent", "id": "reviewer"},
                 "next_status_key": "accept"},
                {"status_key": "accept", "handler": {"type": "member", "id": "owner"}},
            ]}}
        if args == ("project", "resource", "list", "project"):
            return [{"resource_type": "github_repo", "resource_ref": {"url": "https://github.com/" + REPO,
                                                                       "ref": "main"}}]
        assert args[:2] == ("issue", "get")
        return self.issues[args[2]].copy()

    def api(self, method, path, patch):
        if method == "POST" and path.startswith("/api/issues/") and path.endswith("/comments"):
            issue_id = path.split("/")[3]
            self.suppressed_comments.append((issue_id, patch["content"], patch.get("suppress_agent_ids")))
            self.added_comments.append((issue_id, patch["content"]))
            return {}
        assert method == "PUT" and path.startswith("/api/issues/")
        issue = self.issues[path.rsplit("/", 1)[1]]
        assert patch["expected_revision"] == issue["revision"]
        if self.put_conflict_once:
            self.put_conflict_once = False
            issue["revision"] += 1
            raise HTTPError(path, 409, "conflict", {}, None)
        if patch.get("status") == "accept":
            assert patch == {"status": "accept", "expected_revision": issue["revision"], "suppress_run": True,
                             "assignee_type": "member", "assignee_id": "owner"}
            self.bounces.append(issue["id"])
            issue.update(status="accept", assignee_type="member", assignee_id="owner",
                         revision=issue["revision"] + 1)
            return
        if patch.get("status") == "pushing":
            assert (patch["suppress_run"] is False and patch["assignee_type"] == "agent"
                    and patch["assignee_id"] == "developer" and bool(patch.get("handoff_note")))
            self.delivery_returns.append((issue["id"], patch))
            issue.update(status="pushing", assignee_type="agent", assignee_id="developer",
                         revision=issue["revision"] + 1)
            return
        assert patch == {"status": "done", "expected_revision": issue["revision"], "suppress_run": True}
        self.writes.append(issue["id"])
        issue.update(status="done", revision=issue["revision"] + 1)


class Tests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = {"owner": "owner", "project": "project", "acceptance": "accept", "repository": REPO,
                    "enabled_at": "2026-11-21T06:30:00Z"}
        policy = {"pass_status": "accept", "delivery_status": "pushing", "owner": "owner",
                  "workflow": "workflow", "reviewer": "reviewer",
                  "projects": {"project": {"developer": "developer", "repository": REPO, "branch": "main",
                                           "checks": [{"app": "github-actions", "name": "check"}]}}}
        self.native = Native()
        self.relay = Relay({"database": str(Path(folder.name) / "state"), "workspace_id": "workspace",
                            "team_review": policy, "approved_merge": settings}, self.native)
        TeamReview(self.relay)
        self.prs = {}
        self.tips = {}
        self.merges = []
        self.check = {"id": 42, "app": {"slug": "github-actions"}, "name": "check", "head_sha": HEAD,
                      "pull_requests": [{"number": 18, "head": {"sha": HEAD}}],
                      "status": "completed", "conclusion": "success"}
        self.add_review(ISSUE, 18, TARGET, checks=[{"id": 42}])
        self.lane = ApprovedMerge(self.relay, self.github, self.merge)

    def add_review(self, issue, number, target, checks=(), **overrides):
        self.native.issues[issue] = {"id": issue, "project_id": "project", "workspace_id": "workspace",
                                     "status": "accept", "assignee_type": "member", "assignee_id": "owner",
                                     "revision": 7, **overrides}
        self.native.events[issue] = [{"id": "entered", "action": "status_changed",
                                     "created_at": "2026-11-21T06:31:00Z", "details": {"to": "accept"}}]
        claim = {"project": "project", "claim": "review-" + str(number), "target": "accept", "checks": checks,
                 "issue_sources": {k: hashlib.sha256((self.native.issues[issue].get(k) or "").encode()).hexdigest()
                                   for k in ("title", "description")}}
        with self.relay.db() as db:
            db.execute("INSERT INTO team_review VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (REPO, number, target, BASE, HEAD, issue, "complete", json.dumps(claim), "run",
                        json.dumps({"outcome": "pass", "claim": claim["claim"]})))
        self.prs[number] = {"number": number, "state": "open", "draft": False, "mergeable": True, "merged": False,
                            "head": {"sha": HEAD, "repo": {"full_name": REPO}},
                            "base": {"sha": BASE, "ref": target, "repo": {"full_name": REPO}}}
        self.tips[target] = BASE

    def github(self, route, paginate=False):
        if "/pulls/" in route:
            return copy.deepcopy(self.prs[int(route.rsplit("/", 1)[1])])
        if "/check-runs?" in route:
            assert paginate
            return [{"total_count": 1, "check_runs": [self.check]}]
        assert "/git/ref/heads/" in route
        return {"object": {"sha": self.tips[route.split("/git/ref/heads/")[1]]}}

    def merge(self, route, head):
        number = int(route.rsplit("/", 1)[1])
        assert head == HEAD
        self.merges.append(number)
        pr = self.prs[number]
        pr.update(merged=True, state="closed", merge_commit_sha=MERGED)
        self.tips[pr["base"]["ref"]] = MERGED
        return {"merged": True}

    def approve(self, issue=ISSUE, **overrides):
        self.native.comments[issue] = [{"id": "comment", "issue_id": issue, "author_type": "member",
                                       "author_id": "owner", "content": "同意", "revision": 1,
                                       "created_at": "2026-11-21T06:32:00Z", **overrides}]

    def risk_mode(self, mode="risk_based"):
        self.relay.config["approved_merge"]["approval_mode"] = mode
        self.prs[18].update(labels=[], changed_files=1, additions=10, deletions=2)
        self.files = [[{"filename": "auth/login.py"}]]
        self.routes = []
        self.combined = {"total_count": 0, "state": "pending"}
        self.extra_checks = []
        self.lane = ApprovedMerge(self.relay, self.risk_github, self.merge)

    def risk_github(self, route, paginate=False):
        self.routes.append(route)
        if "/files?" in route:
            self.assertTrue(paginate)
            return self.files
        if route.endswith("/status"):
            return self.combined
        result = self.github(route, paginate)
        if "/check-runs?" in route:
            result[0]["check_runs"].extend(self.extra_checks)
            result[0]["total_count"] = len(result[0]["check_runs"])
        return result

    def test_default_mode_waits_locally_without_any_github_calls(self):
        self.lane.github = Mock(side_effect=AssertionError("must remain local"))
        for _ in range(4):
            self.lane.tick()
        self.lane.github.assert_not_called()
        self.assertEqual(self.merges, [])

    def test_high_risk_wait_is_cached_across_ticks_and_consumer_restarts(self):
        self.risk_mode()
        for _ in range(4):
            self.lane = ApprovedMerge(self.relay, self.risk_github, self.merge)
            self.lane.tick()
        self.assertEqual(self.routes, [f"repos/{REPO}/pulls/18",
                                       f"repos/{REPO}/pulls/18/files?per_page=100"])
        self.assertEqual(self.merges, [])
        with self.relay.db() as db:
            self.assertEqual(tuple(db.execute("SELECT * FROM approved_merge_risk").fetchone()),
                             ("review-18", HEAD, 1))
        # Cached risk cannot substitute for PR / exact reviewed CI validation.
        self.approve()
        self.check["conclusion"] = "failure"
        self.lane.tick()
        self.assertEqual(self.merges, [])
        self.check["conclusion"] = "success"
        self.prs[18]["head"]["sha"] = MERGED
        self.lane.tick()
        self.assertEqual(self.merges, [])
        self.prs[18]["head"]["sha"] = HEAD
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([18], [ISSUE]))
        self.assertEqual(sum("/files?" in route for route in self.routes), 1)

    def test_failed_risk_read_does_not_cache_or_merge_and_recovers(self):
        self.risk_mode()
        github = self.lane.github

        def unavailable(route, paginate=False):
            if "/files?" in route:
                raise subprocess.CalledProcessError(1, ["gh"], stderr="TLS handshake timeout")
            return github(route, paginate)

        self.lane.github = unavailable
        self.lane.tick()
        with self.relay.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM approved_merge_risk").fetchone()[0], 0)
        self.assertEqual(self.merges, [])
        self.lane.github = github
        self.lane.tick()
        before = self.routes.copy()
        self.lane.tick()
        self.assertEqual(self.routes, before)
        self.assertEqual(self.merges, [])

    def assert_manual_wait_survives_restarts(self):
        before = self.routes.copy()
        for _ in range(3):
            self.lane = ApprovedMerge(self.relay, self.risk_github, self.merge)
            self.lane.tick()
        self.assertEqual(self.routes, before)
        self.assertEqual((self.merges, self.native.writes), ([], []))

    def test_first_risk_read_caches_an_advanced_base_without_reading_files(self):
        self.risk_mode()
        self.prs[18]["base"]["sha"] = MERGED
        self.lane.tick()
        self.assertEqual(self.routes, [f"repos/{REPO}/pulls/18"])
        self.assert_manual_wait_survives_restarts()
        # Owner approval resumes validation but cannot authorize the stale base.
        self.approve()
        self.lane.tick()
        self.assertGreater(len(self.routes), 1)
        self.assertFalse(any("/files?" in route for route in self.routes))
        self.assertEqual((self.merges, self.native.writes), ([], []))

    def test_first_risk_read_caches_a_closed_pr_without_reading_files(self):
        self.risk_mode()
        self.prs[18]["state"] = "closed"
        self.lane.tick()
        self.assertEqual(self.routes, [f"repos/{REPO}/pulls/18"])
        self.assert_manual_wait_survives_restarts()

    def assert_low_risk_change_requires_owner(self, change):
        self.risk_mode()
        self.files = [[{"filename": "docs/help.md"}]]
        self.check["conclusion"] = "failure"
        self.lane.tick()  # Cache low risk while waiting for CI.
        self.prs[18].update(change)
        self.check["conclusion"] = "success"
        self.lane.tick()
        self.assert_manual_wait_survives_restarts()
        self.assertEqual(sum("/files?" in route for route in self.routes), 1)
        # Approval bypasses the manual cache and runs the unchanged merge gates.
        before = len(self.routes)
        self.approve()
        self.lane.tick()
        self.assertGreater(len(self.routes), before)
        self.assertEqual((self.merges, self.native.writes), ([], []))

    def test_cached_low_risk_base_advance_stops_all_github_polling(self):
        self.assert_low_risk_change_requires_owner({
            "base": {**self.prs[18]["base"], "sha": MERGED},
        })

    def test_cached_low_risk_closed_pr_stops_all_github_polling(self):
        self.assert_low_risk_change_requires_owner({"state": "closed"})

    def test_cached_low_risk_draft_with_manual_label_stops_all_github_polling(self):
        self.assert_low_risk_change_requires_owner({
            "draft": True, "labels": [{"name": "manual-review"}],
        })

    def test_cached_low_risk_conflict_with_manual_label_stops_all_github_polling(self):
        self.assert_low_risk_change_requires_owner({
            "mergeable": False, "labels": [{"name": "manual-review"}],
        })

    def test_mismatched_pr_head_cannot_populate_the_review_risk_cache(self):
        self.risk_mode()
        self.prs[18]["head"]["sha"] = MERGED
        self.lane.tick()
        with self.relay.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM approved_merge_risk").fetchone()[0], 0)
        self.assertFalse(any("/files?" in route for route in self.routes))
        self.assertEqual(self.merges, [])

    def test_other_pr_bindings_cannot_cache_a_stale_base_or_closed_state(self):
        self.risk_mode()
        original = copy.deepcopy(self.prs[18])
        for side, key, value in (("base", "ref", "another-target"),
                                 ("base", "repo", {"full_name": "other/repo"}),
                                 ("head", "repo", {"full_name": "other/repo"})):
            with self.subTest(side=side, key=key):
                self.prs[18] = copy.deepcopy(original)
                self.prs[18].update(state="closed")
                self.prs[18]["base"]["sha"] = MERGED
                self.prs[18][side][key] = value
                self.lane.tick()
                with self.relay.db() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM approved_merge_risk").fetchone()[0], 0)
        self.assertFalse(any("/files?" in route for route in self.routes))
        self.assertEqual((self.merges, self.native.writes), ([], []))

    def test_evidence_gaps_remain_pending_in_both_team_modes(self):
        self.risk_mode()
        with self.relay.db() as db:
            row = db.execute("SELECT claim, result FROM team_review").fetchone()
            claim, result = json.loads(row["claim"]), json.loads(row["result"])
            claim["evidence_contract"] = {"version": "review-evidence/v1", "sources": claim["issue_sources"]}
            result["evidence"] = {"readiness": "gaps"}
            db.execute("UPDATE team_review SET claim=?, result=?", (json.dumps(claim), json.dumps(result)))
        self.files = [[{"filename": "docs/help.md"}]]
        self.native.pr_completion_disabled = False
        self.lane.tick()
        self.assertEqual((self.merges, self.native.automation_writes), ([], [ISSUE]))
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([18], []))
        self.assertEqual(self.native.issues[ISSUE]["status"], "accept")
        # Switching to review_pass cannot bypass an existing merged-but-unverified intent.
        self.relay.config["approved_merge"]["approval_mode"] = "review_pass"
        self.lane = ApprovedMerge(self.relay, self.risk_github, self.merge)
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([18], []))
        with self.relay.db() as db:
            self.assertEqual(db.execute("SELECT state FROM approved_project_merges").fetchone()[0],
                             "merged_pending_verification")

    def test_existing_approval_skips_risk_api_even_without_a_cache(self):
        self.risk_mode()
        self.approve()
        self.lane.needs_owner = Mock(side_effect=AssertionError("risk should be bypassed"))
        self.lane.tick()
        self.assertEqual(self.merges, [18])
        self.assertFalse(any("/files?" in route for route in self.routes))

    def test_invalid_or_revoked_approval_cannot_unblock_cached_high_risk(self):
        self.risk_mode()
        self.lane.tick()
        before = self.routes.copy()
        for bad in ({"revision": 2}, {"author_id": "other"}, {"parent_id": "thread"},
                    {"content": "不同意"}, {"created_at": "2026-11-21T06:30:01Z"}):
            self.approve(**bad)
            self.lane.tick()
        self.assertEqual(self.routes, before)
        self.assertEqual(self.merges, [])

    def test_new_claim_or_head_gets_a_new_risk_assessment(self):
        self.risk_mode()
        self.lane.tick()
        for claim_id, head in (("second-claim", HEAD), ("second-claim", MERGED)):
            with self.relay.db() as db:
                row = db.execute("SELECT claim, result FROM team_review").fetchone()
                claim, result = json.loads(row["claim"]), json.loads(row["result"])
                claim["claim"] = result["claim"] = claim_id
                db.execute("UPDATE team_review SET claim=?, result=?, head=?",
                           (json.dumps(claim), json.dumps(result), head))
            self.prs[18]["head"]["sha"] = head
            self.lane.tick()
            self.lane.tick()
        self.assertEqual(sum("/files?" in route for route in self.routes), 3)
        self.assertEqual(self.merges, [])

    def test_low_risk_files_are_cached_while_waiting_for_ci(self):
        self.risk_mode()
        self.files = [[{"filename": "docs/help.md"}]]
        self.check["conclusion"] = "failure"
        for _ in range(3):
            self.lane.tick()
        self.assertEqual(sum("/files?" in route for route in self.routes), 1)
        self.check["conclusion"] = "success"
        self.lane.tick()
        self.assertEqual(self.merges, [18])
        with self.relay.db() as db:
            self.assertEqual(db.execute("SELECT comment FROM approved_project_merges").fetchone()[0],
                             "review-pass:entered")

    def test_automatic_modes_require_reviewed_ci_and_all_current_checks(self):
        self.risk_mode("review_pass")
        self.combined = {"total_count": 1, "state": "failure"}
        self.lane.tick()
        self.assertEqual(self.merges, [])
        self.combined["state"] = "success"
        self.extra_checks = [{**self.check, "id": 43, "name": "extra", "conclusion": "failure"}]
        self.lane.tick()
        self.assertEqual(self.merges, [])
        self.extra_checks[0]["conclusion"] = "success"
        self.lane.tick()
        self.assertEqual(self.merges, [18])
        self.assertFalse(any("/files?" in route for route in self.routes))

    def test_automatic_modes_reject_missing_ci_and_pre_enable_handoffs(self):
        for mode in ("risk_based", "review_pass"):
            self.risk_mode(mode)
            self.files = [[{"filename": "docs/help.md"}]]
            self.native.events[ISSUE][0]["created_at"] = "2026-11-21T06:29:00Z"
            self.lane.tick()
            self.assertEqual(self.merges, [])
            self.native.events[ISSUE][0]["created_at"] = "2026-11-21T06:31:00Z"
            self.assertFalse(self.lane.checks_green({"checks": []}))

    def test_duplicate_check_ids_never_allow_an_automatic_merge(self):
        self.risk_mode("review_pass")
        self.extra_checks = [dict(self.check, id=43), dict(self.check, id=43, conclusion="failure")]
        for _ in range(2):
            self.lane.tick()
            self.assertEqual(self.merges, [])
            self.extra_checks.reverse()
        self.extra_checks = [dict(self.check, id=43)]
        self.lane.tick()
        self.assertEqual(self.merges, [18])

    def test_recorded_success_cannot_move_to_another_name_or_app(self):
        self.risk_mode("review_pass")
        self.extra_checks = [dict(self.check, id=43)]
        for change in ({"name": "extra"}, {"app": {"slug": "unrelated"}}, {"pull_requests": []},
                       {"pull_requests": [{"number": 19, "head": {"sha": HEAD}}]}):
            with self.subTest(change=change), patch.dict(self.check, change):
                self.lane.tick()
                self.assertEqual(self.merges, [])
        # A newer success can coexist with the original, still-green reviewed check.
        self.lane.tick()
        self.assertEqual(self.merges, [18])

    def test_risk_classifier_handles_labels_size_renames_and_incomplete_pages(self):
        self.risk_mode()
        spec = self.lane.reviewed(ISSUE)
        for change in ({"labels": [{"name": "需要人工核验"}]}, {"changed_files": 20},
                       {"additions": 499, "deletions": 1}):
            with self.subTest(change=change):
                self.assertTrue(self.lane.needs_owner({**self.prs[18], **change}, spec))
        self.assertEqual(self.routes, [])
        for pages in ([], [[{"filename": "docs/help.md", "previous_filename": "auth/login.py"}]],
                      [[{"filename": "docs/help.md"}], [{"filename": "docs/other.md"}]]):
            self.files = pages
            self.assertTrue(self.lane.needs_owner(self.prs[18], spec))

    def test_new_manual_label_blocks_a_previously_cached_low_risk_merge(self):
        self.risk_mode()
        self.files = [[{"filename": "docs/help.md"}]]
        self.check["conclusion"] = "failure"
        self.lane.tick()
        self.prs[18]["labels"] = [{"name": "manual-review"}]
        self.check["conclusion"] = "success"
        self.lane.tick()
        self.assertEqual(self.merges, [])
        before = self.routes.copy()
        self.lane.tick()
        self.assertEqual(self.routes, before)
        self.approve()
        self.lane.tick()
        self.assertEqual(self.merges, [18])

    def test_review_pass_allows_unassigned_acceptance_but_owner_mode_does_not(self):
        self.native.issues[ISSUE].update(assignee_type="none", assignee_id=None)
        self.approve()
        self.lane.tick()
        self.assertEqual(self.merges, [])
        self.risk_mode("review_pass")
        self.lane.tick()
        self.assertEqual(self.merges, [18])

    def test_unknown_merge_response_in_automatic_mode_is_never_replayed(self):
        self.risk_mode("review_pass")
        self.lane.merge = Mock(side_effect=TimeoutError("unknown write outcome"))
        for _ in range(3):
            self.lane.tick()
        self.lane.merge.assert_called_once()
        self.assertEqual(self.native.writes, [])

    def test_merge_write_has_no_automatic_network_retry(self):
        response = subprocess.CompletedProcess([], 1, "", "TLS handshake timeout")
        with patch("approved_merge.subprocess.run", return_value=response) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                merge_pr(f"repos/{REPO}/pulls/18", HEAD)
        run.assert_called_once()
        self.assertIn("PUT", run.call_args.args[0])

    def test_invalid_approval_mode_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "approval mode"):
            ApprovedMerge(self.relay, settings={**self.lane.settings, "approval_mode": "typo"})

    def test_requires_a_fresh_unedited_top_level_owner_approval(self):
        for bad in ({"author_type": "agent"}, {"author_id": "different-member"}, {"revision": 2},
                    {"source_task_id": "agent-run"}, {"content": "> 同意"}, {"parent_id": "reply"},
                    {"created_at": "2026-11-21T06:30:01Z"}):
            self.approve(**bad)
            self.lane.tick()
            self.assertEqual(self.merges, [])
        self.native.events[ISSUE][0]["created_at"] = "2026-11-21T06:28:00Z"
        self.approve(created_at="2026-11-21T06:29:00Z")
        self.lane.tick()
        self.assertEqual(self.merges, [])
        self.approve()
        self.lane.tick()
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([18], [ISSUE]))

    def test_each_issue_uses_its_reviewed_pr_and_actual_target(self):
        self.add_review("second", 22, "main")
        self.add_review("unrelated", 23, "elsewhere", project_id="other")
        self.approve()
        self.approve("second")
        self.approve("unrelated")
        self.lane.tick()
        self.assertEqual(self.merges, [18, 22])
        self.assertEqual(self.native.writes, [ISSUE, "second"])
        self.assertEqual(self.tips, {TARGET: MERGED, "main": MERGED, "elsewhere": BASE})

    def test_requires_pinned_base_head_and_successful_reviewed_ci(self):
        self.approve()
        pr = self.prs[18]
        pr["base"]["ref"] = "main"
        self.lane.tick()
        pr["base"]["ref"] = TARGET
        pr["base"]["sha"] = MERGED
        self.lane.tick()
        pr["base"]["sha"] = BASE
        pr["head"]["sha"] = MERGED
        self.lane.tick()
        pr["head"]["sha"] = HEAD
        self.check["conclusion"] = "failure"
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([], []))

    def test_latest_failed_review_supersedes_previous_pass(self):
        self.approve()
        self.add_review(ISSUE, 20, "main")
        with self.relay.db() as db:
            db.execute("UPDATE team_review SET state='stale' WHERE pr=20")
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([], []))

    def test_lost_response_recovers_without_sending_a_second_merge(self):
        self.approve()

        def lose_response(*args):
            self.merge(*args)
            raise TimeoutError("response lost")

        self.lane.merge = lose_response
        self.lane.tick()
        self.assertEqual(self.native.writes, [])
        self.lane.tick()
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([18], [ISSUE]))

    def test_pending_confirmation_is_processed_only_by_its_repository(self):
        self.approve()

        def lose_response(*args):
            self.merge(*args)
            raise TimeoutError("response lost")

        self.lane.merge = lose_response
        self.lane.tick()
        other_repo = "owner/other"
        self.relay.config["team_review"]["projects"]["other"] = {"repository": other_repo}
        settings = {**self.lane.settings, "project": "other", "repository": other_repo}

        class NativeNoCandidates:
            def cli(self, *args):
                assert args == ("issue", "list", "--project", "other", "--status", "accept",
                                "--limit", "100", "--offset", "0")
                return {"issues": [], "has_more": False}

        other = ApprovedMerge(self.relay, self.github, self.merge, settings=settings)
        other.native = NativeNoCandidates()
        other.tick()
        self.assertEqual(self.native.writes, [])
        self.lane.tick()
        self.assertEqual(self.native.writes, [ISSUE])

    def test_github_rejection_leaves_open_and_allows_a_new_approval(self):
        self.approve()
        rejected = []

        def reject(route, head):
            rejected.append((route, head))
            return {"merged": False}

        self.lane.merge = reject
        self.lane.tick()
        self.lane.tick()
        self.assertEqual(len(rejected), 1)
        self.assertEqual(self.native.writes, [])
        self.lane.merge = self.merge
        self.approve(id="approval-after-rejection", created_at="2026-11-21T06:33:00Z")
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([18], [ISSUE]))

    def test_confirmed_merge_does_not_close_a_later_verification_round(self):
        self.approve()

        def close_and_reopen(*args):
            self.merge(*args)
            self.native.events[ISSUE].append({"id": "another-round", "action": "status_changed",
                                              "created_at": "2026-11-21T06:33:00Z",
                                              "details": {"to": "accept"}})
            return {"merged": True}

        self.lane.merge = close_and_reopen
        self.lane.tick()
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([18], []))


class DragDoneTests(unittest.TestCase):
    """drag_done: no automatic merge; moving acceptance -> done is the approval."""
    add_review, merge, approve = Tests.add_review, Tests.merge, Tests.approve

    def github(self, route, paginate=False):
        if route.endswith("/status"):
            return {"total_count": 0, "state": "pending"}
        return Tests.github(self, route, paginate)

    def setUp(self):
        Tests.setUp(self)
        self.relay.config["approved_merge"].update(approval_mode="drag_done",
                                                    drag_enabled_at="2026-11-21T06:30:30Z")
        self.lane = ApprovedMerge(self.relay, self.github, self.merge)

    def drag(self, actor="owner", actor_type="member", at="2026-11-21T06:40:00Z", event="dragged"):
        issue = self.native.issues[ISSUE]
        issue.update(status="done", revision=issue["revision"] + 1, updated_at=at)
        self.native.events[ISSUE].append({"id": event, "action": "status_changed", "created_at": at,
                                          "actor_type": actor_type, "actor_id": actor,
                                          "details": {"from": "accept", "to": "done"}})

    def test_reviewed_issue_in_acceptance_is_never_merged_automatically(self):
        for _ in range(3):
            self.lane.tick()
        self.assertEqual(self.merges, [])

    def test_owner_drag_to_done_merges_the_reviewed_pr_once(self):
        self.drag()
        self.lane.tick()
        self.lane.tick()
        self.assertEqual((self.merges, self.native.bounces), ([18], []))
        self.assertEqual(self.native.issues[ISSUE]["status"], "done")
        with self.relay.db() as db:
            self.assertEqual([tuple(r) for r in db.execute("SELECT state, comment FROM approved_project_merges")],
                             [("done", "drag:dragged")])

    def test_drag_by_someone_else_is_returned_to_acceptance_with_a_reason(self):
        self.drag(actor="colleague")
        self.lane.tick()
        self.assertEqual((self.merges, self.native.bounces), ([], [ISSUE]))
        self.assertIn("批准权限", self.native.added_comments[0][1])
        self.relay.config["approved_merge"]["drag_approvers"] = ["*"]
        self.lane = ApprovedMerge(self.relay, self.github, self.merge)
        self.drag(actor="colleague", at="2026-11-21T06:50:00Z", event="second-drag")
        self.lane.tick()
        self.assertEqual(self.merges, [18])

    def test_agent_drag_does_not_count_as_approval(self):
        self.drag(actor="owner", actor_type="agent")
        self.lane.tick()
        self.assertEqual((self.merges, self.native.bounces), ([], [ISSUE]))

    def test_moved_base_conflict_or_failed_checks_return_to_delivery(self):
        self.prs[18]["base"]["sha"] = "d" * 40
        self.drag()
        self.lane.tick()
        self.assertEqual((self.merges, self.native.bounces, len(self.native.delivery_returns)), ([], [], 1))
        self.assertEqual((self.native.issues[ISSUE]["status"], self.native.issues[ISSUE]["assignee_id"]),
                         ("pushing", "developer"))
        self.assertIn("目标分支已前进", self.native.delivery_returns[-1][1]["handoff_note"])
        self.assertEqual(self.native.suppressed_comments[-1][2], ["developer"])
        self.assertIn("目标分支已前进", self.native.added_comments[-1][1])

        self.prs[18]["base"]["sha"] = BASE
        self.prs[18]["mergeable"] = False
        self.drag(at="2026-11-21T06:45:00Z", event="conflict-drag")
        self.lane.tick()
        self.assertEqual(len(self.native.delivery_returns), 2)
        self.assertIn("可能有冲突", self.native.delivery_returns[-1][1]["handoff_note"])

        self.prs[18]["mergeable"] = True
        self.check["conclusion"] = "failure"
        self.drag(at="2026-11-21T06:50:00Z", event="ci-drag")
        self.lane.tick()
        self.assertEqual((self.merges, len(self.native.delivery_returns)), ([], 3))
        self.assertIn("CI", self.native.delivery_returns[-1][1]["handoff_note"])
        self.assertIn("CI", self.native.added_comments[-1][1])

    def test_edited_requirement_after_review_returns_to_delivery_unless_already_merged(self):
        self.native.issues[ISSUE]["description"] = "changed after review"
        self.drag()
        self.lane.tick()
        self.assertEqual((self.merges, len(self.native.delivery_returns)), ([], 1))
        self.assertEqual(self.native.issues[ISSUE]["status"], "pushing")
        self.assertIn("工单内容在审查后已变更", self.native.delivery_returns[-1][1]["handoff_note"])

        self.prs[18].update(merged=True, state="closed")
        self.drag(at="2026-11-21T06:50:00Z", event="merged-drag")
        self.lane.tick()
        self.assertEqual((len(self.native.delivery_returns), self.native.issues[ISSUE]["status"]), (1, "done"))

    def test_pr_merged_elsewhere_lets_the_issue_stay_done(self):
        self.prs[18].update(merged=True, state="closed", head={"sha": "e" * 40, "repo": {"full_name": REPO}})
        self.drag()
        self.lane.tick()
        self.assertEqual((self.merges, self.native.bounces, self.native.delivery_returns), ([], [], []))
        self.assertEqual(self.native.issues[ISSUE]["status"], "done")

    def test_unknown_mergeability_waits_instead_of_bouncing(self):
        self.prs[18]["mergeable"] = None
        self.drag()
        self.lane.tick()
        self.assertEqual((self.merges, self.native.bounces, self.native.delivery_returns), ([], [], []))
        self.prs[18]["mergeable"] = True
        self.lane.tick()
        self.assertEqual(self.merges, [18])

    def test_old_or_unreviewed_done_issues_are_ignored_and_not_polled_again(self):
        self.drag(at="2026-11-21T06:30:10Z")  # before drag_enabled_at
        self.lane.tick()
        reads = self.native.timeline_reads
        self.lane.tick()
        self.lane.tick()
        self.assertEqual((self.merges, self.native.bounces, self.native.delivery_returns), ([], [], []))
        self.assertEqual(self.native.timeline_reads, reads)

    def test_github_rejection_returns_to_delivery_survives_put_conflict_and_can_retry(self):
        attempts = []
        self.lane.merge = lambda route, head: attempts.append(head) or {"merged": False}
        self.native.put_conflict_once = True
        self.drag()
        self.lane.tick()  # Merge rejected, PUT to pushing gets 409 conflict.
        self.assertEqual((len(attempts), len(self.native.delivery_returns), self.native.issues[ISSUE]["status"]),
                         (1, 0, "done"))
        self.lane.tick()  # Reconciles return to delivery without calling merge() a second time!
        self.assertEqual((len(attempts), len(self.native.delivery_returns)), (1, 1))
        self.assertEqual((self.native.issues[ISSUE]["status"], self.native.issues[ISSUE]["assignee_id"]),
                         ("pushing", "developer"))
        self.assertIn("GitHub 拒绝合并", self.native.delivery_returns[-1][1]["handoff_note"])
        self.assertIn("GitHub 拒绝合并", self.native.added_comments[-1][1])
        self.lane.merge = self.merge
        self.drag(at="2026-11-21T06:50:00Z", event="second-drag")
        self.lane.tick()
        self.assertEqual(self.merges, [18])

    def test_owner_comment_still_approves_in_drag_mode(self):
        self.approve()
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([18], [ISSUE]))
        self.lane.tick()  # The controller's own move to done must not trigger a second merge.
        self.assertEqual(self.merges, [18])


class DragWithRiskBasedTests(DragDoneTests):
    """risk_based + drag_approval: low-risk PRs still auto-merge; drags approve the rest."""

    def setUp(self):
        Tests.setUp(self)
        self.relay.config["approved_merge"].update(approval_mode="risk_based", drag_approval=True,
                                                    drag_approvers=["*"], drag_enabled_at="2026-11-21T06:30:30Z")
        self.prs[18].update(labels=[], changed_files=1, additions=10, deletions=2)
        self.files = [[{"filename": "auth/login.py"}]]   # sensitive -> needs a person
        self.lane = ApprovedMerge(self.relay, self.github, self.merge)

    def github(self, route, paginate=False):
        if "/files?" in route:
            return self.files
        return DragDoneTests.github(self, route, paginate)

    def test_reviewed_issue_in_acceptance_is_never_merged_automatically(self):
        for _ in range(3):   # high risk stays waiting
            self.lane.tick()
        self.assertEqual(self.merges, [])

    def test_low_risk_pr_still_merges_automatically(self):
        self.files = [[{"filename": "docs/readme.md"}]]
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([18], [ISSUE]))

    def test_any_member_drag_approves_a_high_risk_pr(self):
        self.drag(actor="colleague")
        self.lane.tick()
        self.assertEqual((self.merges, self.native.bounces), ([18], []))

    def test_drag_by_someone_else_is_returned_to_acceptance_with_a_reason(self):
        self.drag(actor="bot", actor_type="agent")
        self.lane.tick()
        self.assertEqual((self.merges, self.native.bounces), ([], [ISSUE]))
        self.assertIn("Agent 不算", self.native.added_comments[0][1])
