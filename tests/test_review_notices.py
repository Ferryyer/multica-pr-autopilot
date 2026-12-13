from datetime import datetime, timezone
import json
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from uuid import uuid4

from relay import Relay
from review_notices import ReviewNotices
from team_review import TeamReview

REPO = "example/automation"
BASE, HEAD = "a" * 40, "b" * 40
CHECK = {"app": "github-actions", "name": "full", "workflow": ".github/workflows/ci.yml"}
PRIVATE = "/home/example/private/secret/token.txt"
DEVELOPER = "00000000-0000-4000-8000-000000000001"
OTHER_AGENT = "00000000-0000-4000-8000-000000000002"


class Native:
    def __init__(self, issue, run):
        self.issue = issue
        self.runs = [run]
        self.comments = []
        self.calls = []
        self.api_calls = []
        self.preview = {"agents": [{"id": issue["assignee_id"]}]}
        self.preview_error = None
        self.on_preview = lambda: None
        self.trigger_candidates = {issue["assignee_id"]}
        self.started_agents = set()
        self.post_attempts = 0
        self.fail_post = None
        self.on_post = lambda: None

    def cli(self, *args):
        self.calls.append(args)
        if args[:2] == ("issue", "list"):
            assert args[2:4] == ("--status", "push")
            assert args[4:6] == ("--project", "project")
            issues = [dict(self.issue)] if self.issue["status"] == "push" else []
            return {"issues": issues, "has_more": False}
        if args[:2] in (("issue", "get"), ("issue", "runs")):
            assert args[2] == self.issue["id"]
            return dict(self.issue) if args[1] == "get" else self.runs
        assert args == ("issue", "comment", "list", self.issue["id"], "--roots-only")
        return self.comments

    def api(self, method, path, data):
        self.api_calls.append((method, path, data))
        comments = f"/api/issues/{self.issue['id']}/comments"
        assert method == "POST"
        if path == comments + "/trigger-preview":
            self.on_preview()
            if self.preview_error:
                raise self.preview_error
            return self.preview
        assert path == comments
        self.post_attempts += 1
        self.on_post()
        comment = {"id": str(uuid4()), "content": data["content"]}
        if self.fail_post != "before":
            self.comments.append(comment)
            # A member comment schedules remaining targets after filtering per-comment suppression.
            self.started_agents.update(self.trigger_candidates.difference(data.get("suppress_agent_ids", [])))
        if self.fail_post:
            raise TimeoutError("response unknown: " + PRIVATE)
        return comment


class Tests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.issue = {
            "id": str(uuid4()), "identifier": "OPS-7", "status": "push", "revision": 1,
            "workspace_id": "test", "project_id": "project",
            "assignee_type": "agent", "assignee_id": DEVELOPER,
        }
        self.now = 1000
        self.run = {
            "id": "delivery-1", "status": "completed", "kind": "direct", "agent_id": DEVELOPER,
            "issue_id": self.issue["id"], "workspace_id": "test",
            "completed_at": datetime.fromtimestamp(self.now, timezone.utc).isoformat(),
        }
        self.set_receipt()
        self.native = Native(self.issue, self.run)
        self.project = {"developer": DEVELOPER, "repository": REPO, "branch": "main", "checks": [CHECK]}
        self.policy = {"delivery_status": "push", "projects": {"project": self.project}}
        self.relay = Relay({"database": temp.name + "/relay.db", "team_review": self.policy,
                            "workspace_id": "test"}, self.native)
        TeamReview(self.relay)
        self.pr = {
            "number": 5, "state": "open", "draft": False, "body": "Closes OPS-7",
            "base": {"ref": "main", "sha": BASE, "repo": {"full_name": REPO}},
            "head": {"ref": "feature", "sha": HEAD, "repo": {"full_name": REPO}},
        }
        self.check = {"id": 1, "name": "full", "app": {"slug": "github-actions"}, "head_sha": HEAD,
                      "status": "in_progress", "conclusion": None,
                      "pull_requests": [{"number": 5, "head": {"sha": HEAD}}],
                      "details_url": f"https://github.com/{REPO}/actions/runs/4/job/9"}
        self.workflow_run = {"id": 4, "run_attempt": 1, "status": "completed", "head_sha": HEAD,
                             "event": "pull_request", "conclusion": "success", "path": CHECK["workflow"],
                             "pull_requests": [{"number": 5, "head": {"sha": HEAD},
                                                "base": {"ref": "main", "sha": BASE}}]}
        self.github = Mock(side_effect=self.github_response)

    def set_receipt(self, **overrides):
        value = {"issue": self.issue["id"], "repository": REPO, "ready": True, "pr": 5,
                 "head": HEAD, "base_ref": "main", "head_ref": "feature", **overrides}
        self.run["result"] = {"output": "```pr-delivery\n" + json.dumps(value) + "\n```"}

    def github_response(self, route, paginate=False):
        if route == f"repos/{REPO}/pulls/5":
            return self.pr
        if route.startswith(f"repos/{REPO}/commits/{HEAD}/check-runs?"):
            self.assertTrue(paginate)
            return [{"total_count": 1, "check_runs": [self.check]}]
        if route.endswith("/actions/runs/4"):
            return self.workflow_run
        if route.endswith("/actions/jobs/9"):
            return {"id": 9, "run_id": 4, "run_attempt": 1, "status": "completed", "head_sha": HEAD,
                    "name": "full", "conclusion": "success",
                    "check_run_url": f"https://api.github.com/repos/{REPO}/check-runs/1"}
        if route.startswith(f"repos/{REPO}/contents/{CHECK['workflow']}?ref="):
            return {"type": "file", "sha": BASE}
        self.fail(f"unexpected GitHub request {route}")

    def tick(self):
        # The relay constructs a new consumer each tick, including after restart.
        ReviewNotices(self.relay, self.github, clock=lambda: self.now).tick()

    def add_review(self, outcome=None, state="complete", base="main", prior_runs=(), **claim):
        result = (json.dumps({"outcome": outcome, "summary": PRIVATE,
                              "findings": [{"blocking": True, "locally_fixable": True}]})
                  if outcome else None)
        with self.relay.db() as db:
            db.execute("INSERT INTO team_review VALUES (?,?,?,?,?,?,?,?,?,?)", (
                REPO, 5, base, BASE, "c" * 40, self.issue["id"], state,
                json.dumps({"id": str(uuid4()), "prior_runs": list(prior_runs), **claim}), None, result,
            ))

    def states(self):
        with self.relay.db() as db:
            return [tuple(row) for row in db.execute(
                "SELECT reason_code,state FROM team_review_notices ORDER BY rowid")]

    def assert_notice(self, reason, message):
        self.assertEqual(self.native.post_attempts, 1)
        self.assertFalse(self.native.started_agents)
        self.assertEqual(self.states(), [(reason, "posted")])
        content = self.native.comments[0]["content"]
        self.assertTrue(content.startswith("派审提示："))
        self.assertIn(message, content)
        self.assertRegex(content, r"<!-- review-notice:[0-9a-f]{64} -->")
        self.assertNotIn(PRIVATE, content)

    def test_default_off_and_explicit_project_override(self):
        self.run["result"] = None
        self.tick()
        self.policy["status_notices"] = True
        self.project["status_notices"] = False
        self.tick()
        self.assertEqual(self.native.calls, [])
        self.assertEqual(self.native.api_calls, [])
        self.github.assert_not_called()
        self.policy.pop("status_notices")
        self.project["status_notices"] = {}
        self.tick()
        self.assert_notice("delivery_receipt_missing", "最终答复正文")

    def test_missing_or_invalid_receipt_uses_final_output_only_once(self):
        self.policy["status_notices"] = True
        self.project["require_branch_receipt"] = True
        self.set_receipt(head_ref=PRIVATE + " " * 20 + "z" * 2000)
        self.native.comments.append({"content": "```pr-delivery\n{}\n```"})
        self.tick()
        self.tick()
        self.github.assert_not_called()
        self.native.comments.pop(0)
        self.assert_notice("delivery_receipt_missing", "仅写在评论里无法触发派审")

    def test_failed_delivery_has_no_usable_receipt(self):
        self.policy["status_notices"] = True
        self.run["status"] = "failed"
        self.tick()
        self.assert_notice("delivery_receipt_missing", "最新开发交付运行")
        self.github.assert_not_called()

    def test_latest_run_must_be_scoped_and_no_developer_run_may_be_active(self):
        self.policy["status_notices"] = True
        self.run["result"] = None
        for status in ("queued", "dispatched", "running", "waiting_local_directory"):
            self.native.runs[:] = [self.run, {**self.run, "id": "old-active", "status": status}]
            self.tick()
        self.native.runs[:] = [{**self.run, "issue_id": str(uuid4())}]
        self.tick()
        self.native.runs[:] = [self.run]
        self.issue["assignee_id"] = "other-agent"
        self.tick()
        self.assertEqual(self.native.post_attempts, 0)
        self.github.assert_not_called()

    def test_active_review_states_block_notices(self):
        self.policy["status_notices"] = True
        self.run["result"] = None
        for state in ("preparing", "intent", "running", "uncertain", "result_intent", "scope_stale"):
            self.add_review(state=state)
            self.tick()
            with self.relay.db() as db:
                db.execute("DELETE FROM team_review")
        self.assertEqual(self.native.post_attempts, 0)
        self.github.assert_not_called()

    def test_owner_blocker_persists_on_same_pr_and_target_across_heads(self):
        self.policy["status_notices"] = True
        self.add_review(outcome="owner")
        self.tick()
        self.now += 600
        self.tick()
        self.assert_notice("owner_required", "等待负责人裁决")
        self.github.assert_not_called()

    def test_handback_uses_latest_cycle_and_requires_new_run(self):
        self.policy["status_notices"] = True
        self.add_review(outcome="handback", prior_runs=["previous-cycle"])
        self.add_review(outcome="handback", prior_runs=[self.run["id"]])
        self.tick()
        self.tick()
        self.assert_notice("waiting_for_new_delivery", "交回后产生一次新的")
        self.github.assert_not_called()
        self.native.runs.insert(0, {**self.run, "id": "new-delivery"})
        self.tick()
        self.assertEqual(self.native.post_attempts, 1)
        self.assertEqual(self.github.call_count, 1)

    def test_legacy_handback_is_distinct_from_owner_blocker(self):
        self.policy["status_notices"] = True
        self.add_review(outcome="owner", reworks=2, prior_runs=[self.run["id"]])
        self.tick()
        self.assert_notice("waiting_for_new_delivery", "返工已达上限")
        self.github.assert_not_called()

    def test_ci_grace_and_posted_notice_do_not_repeat_github_requests(self):
        self.policy["status_notices"] = True
        self.tick()
        self.assertEqual(self.github.call_count, 1)
        for _ in range(8):
            self.now += 10
            self.tick()
        self.assertEqual(self.native.post_attempts, 0)
        self.assertEqual(self.github.call_count, 1)
        self.now += 10
        self.tick()
        self.assert_notice("waiting_for_pr_or_ci", "必过 GitHub Actions 检查尚未通过")
        self.assertEqual(self.github.call_count, 3)
        self.now += 600
        self.tick()
        self.assertEqual(self.github.call_count, 3)
        self.assertEqual(self.native.post_attempts, 1)

    def test_project_grace_overrides_global_and_uses_first_seen_without_timestamp(self):
        self.policy["status_notices"] = {"grace_seconds": 90}
        self.project["status_notices"] = {"grace_seconds": 20}
        self.run["completed_at"] = None
        self.now += 600
        self.tick()
        self.now += 10
        self.tick()
        self.assertEqual(self.native.post_attempts, 0)
        self.now += 10
        self.tick()
        self.assert_notice("waiting_for_pr_or_ci", "GitHub Actions")

    def test_early_draft_or_missing_link_notice(self):
        for changes, message in (
            ({"draft": True}, "仍为草稿"),
            ({"body": "Details Closes OPS-7\n" + PRIVATE}, "Closes OPS-7"),
        ):
            with self.subTest(changes=changes):
                self.policy["status_notices"] = True
                self.pr.update(draft=False, body="Closes OPS-7")
                self.pr.update(changes)
                self.tick()
                self.tick()
                self.assert_notice("waiting_for_pr_or_ci", message)
                self.assertEqual(self.github.call_count, 1)
                self.reset_notices()

    def test_closed_pr_not_found_and_wrong_target_each_report_precisely(self):
        self.policy["status_notices"] = {"grace_seconds": 0}
        self.pr["state"] = "closed"
        self.tick()
        self.assert_notice("waiting_for_pr_or_ci", "尚未打开")
        self.reset_notices()

        self.pr["state"] = "open"
        self.pr["base"]["ref"] = PRIVATE
        self.tick()
        self.assert_notice("waiting_for_pr_or_ci", "目标分支")
        self.reset_notices()

        self.github.side_effect = subprocess.CalledProcessError(1, "gh", stderr="gh: Not Found (HTTP 404)")
        self.tick()
        self.assert_notice("waiting_for_pr_or_ci", "PR 不可见")

    def reset_notices(self):
        self.native.comments.clear()
        self.native.post_attempts = 0
        self.github.reset_mock()
        with self.relay.db() as db:
            db.execute("DELETE FROM team_review_notices")

    def test_successful_ci_and_transient_github_errors_are_probed_infrequently(self):
        self.policy["status_notices"] = {"grace_seconds": 0}
        self.check.update(status="completed", conclusion="success")
        self.tick()
        self.assertEqual(self.github.call_count, 6)
        self.now += 10
        self.tick()
        self.assertEqual(self.github.call_count, 6)
        self.now += 290
        self.github.side_effect = TimeoutError(PRIVATE)
        self.tick()
        self.now += 10
        self.tick()
        self.assertEqual(self.github.call_count, 7)
        self.assertEqual(self.native.post_attempts, 0)
        self.assertNotIn(PRIVATE, self.fact_data())

    def test_successful_push_workflow_does_not_pass_pull_request_ci_gate(self):
        self.policy["status_notices"] = {"grace_seconds": 0}
        self.check.update(status="completed", conclusion="success")
        self.workflow_run["event"] = "push"
        self.tick()
        self.assert_notice("waiting_for_pr_or_ci", "必过 GitHub Actions")

    def test_incomplete_check_results_do_not_generate_failure_notices(self):
        self.policy["status_notices"] = {"grace_seconds": 0}

        def incomplete(route, paginate=False):
            result = self.github_response(route, paginate)
            if "/check-runs?" in route:
                result[0]["total_count"] = 101
            return result

        self.github.side_effect = incomplete
        self.tick()
        self.assertTrue(any("/check-runs?" in call.args[0] for call in self.github.call_args_list))
        self.assertEqual(self.native.post_attempts, 0)

    def test_other_pull_request_success_does_not_suppress_ci_notice(self):
        self.policy["status_notices"] = {"grace_seconds": 0}
        self.check.update(status="completed", conclusion="success")
        self.workflow_run["pull_requests"][0]["number"] += 1
        self.tick()
        self.assert_notice("waiting_for_pr_or_ci", "必过 GitHub Actions")

    def test_all_bases_can_dispatch_without_ci_proof(self):
        self.policy["status_notices"] = {"grace_seconds": 0}
        self.project["review_all_bases"] = True
        self.pr["base"]["ref"] = "release"
        self.tick()
        self.assertEqual(self.native.post_attempts, 0)
        self.assertEqual(self.github.call_count, 1)

    def test_rechecks_eligibility_after_github_probe(self):
        def moved(route, paginate=False):
            self.issue.update(status="in_review", revision=2)
            return self.github_response(route, paginate)

        self.policy["status_notices"] = True
        self.pr["draft"] = True
        self.github.side_effect = moved
        self.tick()
        self.assertEqual(self.native.post_attempts, 0)

    def test_member_comment_suppresses_preview_targets_and_developer_omitted_from_preview(self):
        self.policy["status_notices"] = True
        self.add_review(outcome="owner")
        self.native.preview = {"agents": [{"id": OTHER_AGENT}, {"id": OTHER_AGENT}]}
        self.native.trigger_candidates.add(OTHER_AGENT)
        self.tick()
        self.tick()
        self.assert_notice("owner_required", "等待负责人裁决")
        content = self.native.comments[0]["content"]
        path = f"/api/issues/{self.issue['id']}/comments"
        self.assertEqual(self.native.api_calls, [
            ("POST", path + "/trigger-preview", {"content": content}),
            ("POST", path, {"content": content, "suppress_agent_ids": [DEVELOPER, OTHER_AGENT]}),
        ])
        self.github.assert_not_called()

    def test_unavailable_or_invalid_trigger_preview_prevents_comment_write(self):
        self.policy["status_notices"] = True
        self.run["result"] = None
        self.native.preview_error = HTTPError(PRIVATE, 404, "preview unavailable", None, None)
        self.tick()
        self.native.preview_error = None
        self.native.preview = {"agents": [{"id": PRIVATE}]}
        self.tick()
        self.assertEqual(self.native.post_attempts, 0)
        self.assertEqual(self.states(), [])
        self.assertEqual(len(self.native.api_calls), 2)
        self.assertNotIn(PRIVATE, self.fact_data())
        self.native.preview = {"agents": []}
        self.tick()
        self.assert_notice("delivery_receipt_missing", "最终答复正文")

    def test_reassignment_during_trigger_preview_prevents_comment_write(self):
        self.policy["status_notices"] = True
        self.run["result"] = None
        self.native.on_preview = lambda: self.issue.update(assignee_id=OTHER_AGENT, revision=2)
        self.tick()
        self.assertEqual(len(self.native.api_calls), 1)
        self.assertEqual(self.native.post_attempts, 0)
        self.assertEqual(self.states(), [])

    def test_write_timeout_reconciles_after_restart_without_resending(self):
        self.policy["status_notices"] = True
        self.pr["draft"] = True
        self.native.fail_post = "after"
        self.native.on_post = lambda: self.assertEqual(self.states(), [("waiting_for_pr_or_ci", "intent")])
        self.tick()
        self.assertEqual(self.states(), [("waiting_for_pr_or_ci", "intent")])

        self.relay = Relay(self.relay.config, self.native)
        self.issue.update(status="in_review")
        self.tick()
        self.tick()
        self.assert_notice("waiting_for_pr_or_ci", "仍为草稿")
        self.assertEqual(self.github.call_count, 1)
        self.assertEqual(self.native.calls.count(("issue", "comment", "list", self.issue["id"], "--roots-only")), 1)
        self.assertNotIn(PRIVATE, self.fact_data())

    def test_unknown_write_without_marker_is_held_and_reconciled_later(self):
        self.policy["status_notices"] = True
        self.run["result"] = None
        self.native.fail_post = "before"
        self.tick()
        self.tick()
        self.assertEqual(self.states(), [("delivery_receipt_missing", "intent")])
        self.assertEqual(self.native.post_attempts, 1)
        self.assertFalse(self.native.comments)
        self.now += 300
        self.tick()
        self.assertEqual(self.native.post_attempts, 1)
        self.assertEqual(self.native.calls.count(("issue", "comment", "list", self.issue["id"], "--roots-only")), 2)
        marker = ReviewNotices.marker((self.issue["id"], self.run["id"], "no-head"), "delivery_receipt_missing")
        self.native.comments.append({"content": marker})
        self.now += 300
        self.tick()
        self.assertEqual(self.states(), [("delivery_receipt_missing", "posted")])
        self.assertEqual(self.native.post_attempts, 1)
        self.github.assert_not_called()

    def fact_data(self):
        with self.relay.db() as db:
            return "\n".join(row[0] for row in db.execute(
                "SELECT data FROM facts WHERE kind='review_notices.unconfirmed'"))

    def test_relay_isolates_notices_failure_and_keeps_controller_order(self):
        self.relay.config["approved_merge"] = {"project": "project"}
        with self.relay.db() as db:
            db.execute("INSERT INTO jobs(id,state) VALUES ('personal','dispatching')")
        order = Mock()
        order.notices.side_effect = TypeError(PRIVATE)
        with (patch.object(TeamReview, "tick", order.review),
              patch.object(ReviewNotices, "tick", order.notices),
              patch("approved_merge.ApprovedMerge", return_value=Mock(tick=order.merge)),
              patch.object(self.relay, "reconcile", order.personal)):
            self.relay.tick()
        self.assertEqual([call[0] for call in order.mock_calls], ["review", "notices", "merge", "personal"])
        self.assertEqual(json.loads(self.fact_data()), {"error_type": "TypeError"})


if __name__ == "__main__":
    unittest.main()
