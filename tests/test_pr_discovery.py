"""Offline acceptance PR discovery and crash recovery with synthetic responses."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from ci_control import GitHubCI
from relay import Relay

HEAD, BASE = "a" * 40, "b" * 40
BRANCH = "acceptance/demo"
REPO = "owner/repo"


class PullTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        rule = {
            "name": "test",
            "source": "owner",
            "types": ["new"],
            "group": "demo",
            "repository": REPO,
            "directory": str(root),
        }
        self.config = {"database": str(root / "jobs.db"), "rules": [rule]}
        self.relay = Relay(self.config, Mock())
        self.event = {
            "source": "owner",
            "type": "new",
            "object": "work",
            "summary": "one",
            "idempotency_key": "initial",
        }
        self.jid = self.relay.ingest(self.event)["job"]
        self.data = {"head": HEAD, "base": BASE, "pr_branch": BRANCH}
        self.relay.change(
            self.jid,
            "ci.pr_intent",
            state="pr_pending",
            consumed_version=1,
            data=self.data,
        )
        self.marker = "[relay-job:" + self.jid + "]"
        self.ci = GitHubCI(rule, root)
        self.ci.api = self.api
        self.ci.command = self.command
        self.ci.git = Mock(
            side_effect=lambda *args: BRANCH if args[0] == "branch" else HEAD
        )
        self.pr = {
            "number": 7,
            "body": self.marker + "\n\nDescription",
            "state": "open",
            "draft": True,
            "merged": False,
            "html_url": "https://github.com/owner/repo/pull/7",
            "head": {"ref": BRANCH, "sha": HEAD, "repo": {"full_name": REPO}},
            "base": {"ref": "main", "sha": BASE, "repo": {"full_name": REPO}},
        }
        self.rows = []
        self.sent = []
        self.pages = []
        self.on_page = self.on_write = self.on_detail = None
        self.refs = {BRANCH: HEAD, "main": BASE}

    def listing(self):
        # The list endpoint has merged_at but omits the detail-only merged flag.
        return {k: copy.deepcopy(v) for k, v in self.pr.items() if k != "merged"}

    def send(self, action):
        self.sent.append(action)
        if self.on_write:
            self.on_write()
        self.pr["draft"] = True

    def command(self, args):
        self.assertEqual(args, ["gh", "pr", "ready", "7", "--repo", REPO, "--undo"])
        self.send("redraft")

    def api(self, path, method="GET", body=None):
        route = urlsplit(path)
        prefix = "repos/" + REPO + "/"
        if route.path.startswith(prefix + "git/ref/heads/"):
            branch = route.path.split("git/ref/heads/")[1]
            return {
                "ref": "refs/heads/" + branch,
                "object": {"type": "commit", "sha": self.refs[branch]},
            }
        if method == "POST":
            self.assertEqual(route.path, prefix + "pulls")
            self.assertEqual(
                (body["head"], body["base"], body["draft"]), (BRANCH, "main", True)
            )
            self.assertTrue(body["body"].startswith(self.marker + "\n"))
            self.send("create")
            return copy.deepcopy(self.pr)
        if route.path == prefix + "pulls/7":
            if self.on_detail:
                self.on_detail()
            return copy.deepcopy(self.pr)
        self.assertEqual(route.path, prefix + "pulls")
        query = parse_qs(route.query)
        self.assertEqual((query["state"], query["per_page"]), (["all"], ["100"]))
        page = int(query.get("page", [1])[0])
        self.pages.append(page)
        if self.on_page:
            self.on_page(page)
        return copy.deepcopy(self.rows[100 * (page - 1) : 100 * page])

    def tick(self):
        with patch("ci_control.GitHubCI", return_value=self.ci):
            self.relay.tick()
        return self.relay.get(self.jid)

    def supplement(self):
        self.relay.ingest(
            {**self.event, "idempotency_key": "later", "summary": "changed"}
        )

    def facts(self):
        with self.relay.db() as db:
            return [row[0] for row in db.execute("SELECT kind FROM facts ORDER BY id")]

    def others(self, n):
        return [{"number": 2000 - i, "body": None, "state": "closed"} for i in range(n)]

    def test_page_two_draft_is_reused_without_mutation(self):
        self.rows = self.others(100) + [self.listing()]
        job = self.tick()
        self.assertEqual(self.sent, [])
        self.assertIn(2, self.pages)
        self.assertEqual(job["state"], "quick_check")
        self.assertEqual(json.loads(job["data"])["pr"], 7)

    def test_closed_and_open_duplicates_stop_across_pages(self):
        self.rows = self.others(100) + [self.listing()]
        self.rows[0]["body"] = self.marker
        self.assertEqual(self.tick()["state"], "blocked")
        self.assertFalse(self.sent)

    def test_missing_marker_on_known_number_never_creates_replacement(self):
        self.relay.change(self.jid, "test", data={**self.data, "pr": 7})
        self.rows = [dict(self.listing(), body="edited")]
        self.assertEqual(self.tick()["state"], "blocked")
        self.assertFalse(self.sent)

    def test_fork_with_copied_marker_and_same_head_cannot_be_redrafted(self):
        self.pr.update(draft=False)
        self.pr["head"]["repo"]["full_name"] = "fork/repo"
        self.rows = [self.listing()]
        self.assertEqual(self.tick()["state"], "blocked")
        self.assertFalse(self.sent)

    def test_page_shift_replay_or_overflow_cannot_create_a_pr(self):
        self.rows = self.others(1001)
        self.assertEqual(self.tick()["state"], "blocked")
        self.assertFalse(self.sent)
        self.assertLessEqual(len(self.pages), 11)

    def test_exact_limit_probes_for_a_final_empty_page(self):
        self.rows = self.others(1000)
        self.assertEqual(self.tick()["state"], "quick_check")
        self.assertEqual(self.sent, ["create"])
        self.assertEqual(self.pages, [*range(1, 12), 1])

    def test_first_page_change_blocks_before_creation(self):
        self.rows = self.others(101)

        def shift(page):
            if page == 2:
                self.rows[0]["body"] = self.marker

        self.on_page = shift
        self.assertEqual(self.tick()["state"], "blocked")
        self.assertFalse(self.sent)

    def test_duplicate_numbers_are_not_a_complete_snapshot(self):
        self.rows = self.others(100)
        self.rows.append(self.rows[0])
        self.assertEqual(self.tick()["state"], "blocked")
        self.assertFalse(self.sent)

    def test_malformed_rows_are_never_interpreted_as_absence(self):
        for row in [
            None,
            {},
            {"number": True, "body": None, "state": "closed"},
            {"number": 1, "body": {}, "state": "closed"},
            {"number": 1, "body": None, "state": "open"},
        ]:
            with self.subTest(row=row):
                self.rows = [row]
                with self.assertRaises(ValueError):
                    self.ci.prepare_pr(self.relay.get(self.jid), self.data)
        self.assertFalse(self.sent)

    def test_existing_unmarked_pr_on_the_branch_is_not_adopted(self):
        self.rows = [dict(self.listing(), body="a different task")]
        self.assertEqual(self.tick()["state"], "blocked")
        self.assertFalse(self.sent)

    def test_changed_branches_block_post(self):
        for branch in [BRANCH, "main"]:
            with self.subTest(branch=branch):
                with (
                    patch.dict(self.refs, {branch: "c" * 40}),
                    self.assertRaisesRegex(ValueError, "ref_changed"),
                ):
                    self.ci.prepare_pr(self.relay.get(self.jid), self.data)
        for branch in ["main", "", "acceptance/other"]:
            with (
                self.subTest(local=branch),
                patch.object(self.ci, "git", return_value=branch),
            ):
                with self.assertRaises(ValueError):
                    self.ci.prepare_pr(self.relay.get(self.jid), self.data)
        self.assertFalse(self.sent)

    def test_detail_must_confirm_identity_state_and_branch_before_redraft(self):
        self.rows = [self.listing()]
        base, head = self.pr["base"], self.pr["head"]
        for changes in [
            {"base": dict(base, sha=HEAD)},
            {"base": dict(base, ref="other")},
            {"base": dict(base, repo={"full_name": "other/repo"})},
            {"head": dict(head, ref="acceptance/other")},
            {"head": dict(head, repo=None)},
            {"head": dict(head, sha=BASE)},
            {"state": "closed"},
            {"number": 8},
            {"body": "quoted " + self.marker},
            {"body": None},
            {"merged": True},
            {"draft": 1},
            {"html_url": "https://example.invalid/unexpected"},
        ]:
            with self.subTest(fields=list(changes)):
                with (
                    patch.dict(self.pr, {"draft": False, **changes}),
                    self.assertRaises(ValueError),
                ):
                    self.ci.prepare_pr(self.relay.get(self.jid), self.data)
        self.assertFalse(self.sent)

    def test_new_pr_requires_a_committed_intent_and_a_separate_readback(self):
        observed = []
        self.on_write = lambda: observed.append(self.relay.get(self.jid))
        self.on_detail = lambda: observed.append("detail")
        job = self.tick()
        self.assertEqual(job["state"], "quick_check")
        self.assertEqual(self.sent, ["create"])
        claimed, detail = observed
        self.assertEqual((claimed["state"], detail), ("uncertain", "detail"))
        intent = json.loads(claimed["data"])["pr_write_intent"]
        self.assertEqual(
            intent,
            {
                "operation": "create",
                "repository": REPO,
                "branch": BRANCH,
                "head": HEAD,
                "base": BASE,
            },
        )
        self.assertEqual(self.facts()[-2:], ["ci.pr_write_intent", "ci.pr_created"])
        self.assertNotIn("pr_write_intent", json.loads(job["data"]))

    def test_return_to_draft_requires_fresh_details_on_both_sides(self):
        self.pr["draft"] = False
        self.rows = [self.listing()]
        before = []
        self.on_detail = lambda: before.append(self.pr["draft"])
        self.on_write = lambda: before.append(
            json.loads(self.relay.get(self.jid)["data"])["pr_write_intent"]
        )
        self.assertEqual(self.tick()["state"], "quick_check")
        self.assertEqual(self.sent, ["redraft"])
        self.assertEqual(
            before,
            [
                False,
                {
                    "operation": "redraft",
                    "number": 7,
                    "repository": REPO,
                    "branch": BRANCH,
                    "head": HEAD,
                    "base": BASE,
                },
                True,
            ],
        )

    def test_failed_database_claim_prevents_the_network_write(self):
        original = self.relay.fact

        def fail(db, kind, jid, data):
            if kind == "ci.pr_write_intent":
                raise OSError("synthetic storage fault")
            return original(db, kind, jid, data)

        with patch.object(self.relay, "fact", side_effect=fail):
            self.assertEqual(self.tick()["state"], "pr_pending")
        self.assertFalse(self.sent)
        self.assertNotIn("ci.pr_write_intent", self.facts())

    def test_lost_create_response_remains_uncertain_after_restart(self):
        def lose_response():
            raise TimeoutError("private response text")

        self.on_write = lose_response
        job = self.tick()
        self.assertEqual(job["state"], "uncertain")
        self.assertIn("pr_write_intent", json.loads(job["data"]))
        self.relay = Relay(self.config, Mock())
        self.assertEqual(self.tick(), job)
        self.assertEqual(self.sent, ["create"])
        with self.relay.db() as db:
            record = db.execute(
                "SELECT data FROM facts WHERE kind='ci.pr_unconfirmed'"
            ).fetchone()
        self.assertEqual(json.loads(record[0]), {"error_type": "TimeoutError"})

    def test_lost_draft_conversion_is_not_replayed(self):
        self.pr["draft"] = False
        self.rows = [self.listing()]
        self.on_write = Mock(side_effect=ValueError("invalid response"))
        first = self.tick()
        self.assertEqual(first["state"], "uncertain")
        self.assertEqual(self.tick(), first)
        self.assertEqual(self.sent, ["redraft"])

    def test_mismatched_readback_never_advances_or_retries(self):
        self.on_detail = lambda: self.pr.update(draft=False)
        first = self.tick()
        self.assertEqual(first["state"], "uncertain")
        self.assertEqual(self.tick(), first)
        self.assertEqual(self.sent, ["create"])

    def test_event_during_discovery_prevents_send(self):
        self.on_page = lambda page: self.supplement()
        job = self.tick()
        self.assertEqual(
            (job["state"], job["version"], job["consumed_version"]), ("queued", 2, 1)
        )
        self.assertFalse(self.sent)

    def test_event_during_send_keeps_confirmed_number_for_next_development(self):
        self.on_write = self.supplement
        job = self.tick()
        self.assertEqual(
            (job["state"], job["version"], job["consumed_version"]), ("queued", 2, 1)
        )
        self.assertEqual(job["phase"], "develop")
        self.assertEqual(json.loads(job["data"])["pr"], 7)
        self.assertNotIn("pr_write_intent", json.loads(job["data"]))
        self.assertEqual(self.sent, ["create"])

    def test_pending_job_from_before_the_send_guard_needs_reconciliation(self):
        self.relay.change(self.jid, "fixture", data={"head": HEAD, "base": BASE})
        self.assertEqual(self.tick()["state"], "uncertain")
        self.assertFalse(self.sent)

    def test_development_receipt_binds_the_branch_before_discovery(self):
        self.relay.change(self.jid, "fixture", state="running", run="demo-run", data={})
        response = {"outcome": "done", "head": HEAD, "summary": "prepared"}
        self.relay.accept_receipt(
            self.relay.get(self.jid),
            {
                "id": "demo-run",
                "status": "completed",
                "result": {
                    "output": "```agent-autoloop\n" + json.dumps(response) + "\n```"
                },
            },
        )
        with (
            patch("ci_control.GitHubCI", return_value=self.ci),
            patch.object(self.ci, "validate_head") as validate,
            patch.object(self.ci, "git", side_effect=[BASE, BRANCH]),
        ):
            self.relay.advance(self.relay.get(self.jid))
            validate.assert_called_once_with(HEAD)
        job = self.relay.get(self.jid)
        self.assertEqual(job["state"], "pr_pending")
        self.assertEqual(json.loads(job["data"]), self.data)
        self.assertEqual(self.tick()["state"], "quick_check")
        self.assertEqual(self.sent, ["create"])

    def test_follow_up_during_lost_response_cannot_trigger_another_send(self):
        def interrupt():
            self.supplement()
            raise TimeoutError("unknown result")

        self.on_write = interrupt
        job = self.tick()
        self.assertEqual((job["state"], job["version"]), ("uncertain", 2))
        self.assertEqual(self.tick(), job)
        self.assertEqual(self.sent, ["create"])

    def test_unreadable_preflight_is_retryable_without_a_sent_marker(self):
        with patch.object(self.ci, "api", side_effect=RuntimeError("read interrupted")):
            self.assertEqual(self.tick()["state"], "pr_pending")
        self.assertFalse(self.sent)
        self.assertNotIn("ci.pr_write_intent", self.facts())
        self.assertEqual(self.tick()["state"], "quick_check")
        self.assertEqual(self.sent, ["create"])
