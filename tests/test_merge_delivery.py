"""Exercise the merge consumer of already validated, persisted review receipts."""
import json
import unittest

import test_approved_merge as fixture
from approved_merge import ApprovedMerge


class Tests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.Tests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    def evidence(self, readiness):
        c = self.case
        with c.relay.db() as db:
            row = db.execute("SELECT claim, result FROM team_review WHERE issue=?", (fixture.ISSUE,)).fetchone()
            claim, result = json.loads(row["claim"]), json.loads(row["result"])
            claim["evidence_contract"] = {"version": "review-evidence/v1", "sources": claim["issue_sources"]}
            if readiness is not None:
                result["evidence"] = {"readiness": readiness}
            db.execute("UPDATE team_review SET claim=?, result=? WHERE issue=?",
                       (json.dumps(claim), json.dumps(result), fixture.ISSUE))
        c.approve()

    def assert_pending(self):
        c = self.case
        self.assertEqual(c.merges, [18])
        self.assertEqual(c.native.writes, [])
        self.assertEqual(c.native.issues[fixture.ISSUE]["status"], "accept")
        with c.relay.db() as db:
            row = db.execute("SELECT state, merge_sha FROM approved_project_merges").fetchone()
        self.assertEqual(tuple(row), ("merged_pending_verification", fixture.MERGED))

    def test_owner_approval_merges_but_does_not_erase_delivery_gaps(self):
        self.evidence("gaps")
        self.case.lane.tick()
        self.assert_pending()
        # Restart and repeated polling must not repeat the merge or close it.
        self.case.lane = ApprovedMerge(self.case.relay, self.case.github, self.case.merge)
        self.case.lane.tick()
        self.case.lane.tick()
        self.assert_pending()

    def test_missing_readiness_cannot_be_treated_as_legacy_acceptance(self):
        self.evidence(None)
        self.case.lane.tick()
        self.assert_pending()

    def test_complete_evidence_keeps_the_owner_approved_completion_path(self):
        self.evidence("ready")
        self.case.lane.tick()
        self.assertEqual(self.case.merges, [18])
        self.assertEqual(self.case.native.writes, [fixture.ISSUE])

    def lose_response(self):
        self.case.merge(self.case.lane.route(self.case.lane.reviewed(fixture.ISSUE)), fixture.HEAD)
        raise TimeoutError("merge applied, response lost")

    def test_lost_response_recovers_as_merged_pending_verification(self):
        self.evidence("gaps")
        self.case.lane.merge = lambda *_: self.lose_response()
        self.case.lane.tick()
        self.assertEqual(self.case.native.writes, [])
        self.case.lane.tick()
        self.assert_pending()

    def test_pre_upgrade_sent_intent_does_not_bypass_the_delivery_gate(self):
        self.evidence("gaps")
        self.case.lane.merge = lambda *_: self.lose_response()
        self.case.lane.tick()
        with self.case.relay.db() as db:
            row = db.execute("SELECT spec FROM approved_project_merges").fetchone()
            spec = json.loads(row["spec"])
            spec.pop("issue_sources", None)
            spec.pop("delivery_ready", None)
            db.execute("UPDATE approved_project_merges SET spec=?", (json.dumps(spec),))
        self.case.lane = ApprovedMerge(self.case.relay, self.case.github, self.case.merge)
        self.case.lane.tick()
        self.assert_pending()

    def test_native_pr_event_cannot_close_a_merge_with_evidence_gaps(self):
        self.evidence("gaps")
        c = self.case
        c.native.pr_completion_disabled = False
        merge = c.lane.merge

        def merge_with_native_event(*args):
            result = merge(*args)
            if not c.native.pr_completion_disabled:
                c.native.issues[fixture.ISSUE]["status"] = "done"
            return result

        c.lane.merge = merge_with_native_event
        c.lane.tick()
        self.assertEqual(c.merges, [])
        self.assertEqual(c.native.automation_writes, [fixture.ISSUE])
        c.lane.tick()
        self.assert_pending()

    def test_lost_flag_update_response_is_read_back_before_merging(self):
        self.evidence("gaps")
        c = self.case
        c.native.pr_completion_disabled = False
        cli = c.native.cli

        def lose_flag_response(*args):
            result = cli(*args)
            if args[:2] == ("issue", "update"):
                raise TimeoutError("flag applied; response lost")
            return result

        c.native.cli = lose_flag_response
        c.lane.tick()
        self.assertEqual(c.merges, [])
        c.lane.tick()
        self.assertEqual(c.native.automation_writes, [fixture.ISSUE])
        self.assert_pending()

    def test_unconfirmed_native_setting_does_not_grant_merge_authority(self):
        self.evidence("gaps")
        c = self.case
        c.native.pr_completion_disabled = False
        cli = c.native.cli

        for malformed in ({}, {"auto_complete": None}, {"auto_complete": {"issue_disabled": "false"}}):
            c.native.cli = lambda *args: malformed if args[:2] == ("issue", "pull-requests") else cli(*args)
            c.lane.tick()
            self.assertEqual((c.merges, c.native.writes), ([], []))

        def reject_flag_update(*args):
            if args[:2] == ("issue", "update"):
                raise RuntimeError("update rejected")
            return cli(*args)

        c.native.cli = reject_flag_update
        c.lane.tick()
        c.lane.tick()
        self.assertEqual((c.merges, c.native.writes), ([], []))
