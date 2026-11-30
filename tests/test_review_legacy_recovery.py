"""Review round 1: recover missing historical v0 sources through real lanes."""
import json
from pathlib import Path
import unittest

from approved_merge import ApprovedMerge
import test_team_review as lane
from team_review import TeamReview


class LegacyRecoveryTests(unittest.TestCase):
    setUp = lane.Tests.setUp
    github = lane.Tests.github
    delivery = lane.Tests.delivery
    report = lane.Tests.report

    def rows(self):
        with self.relay.db() as db:
            return [dict(r) for r in db.execute('SELECT * FROM team_review ORDER BY rowid')]

    def restart(self):
        self.gate = TeamReview(self.relay, self.github, lambda *_: '/trusted/snapshot.git')

    def consider(self):
        try:
            return self.gate.consider(self.issue, self.delivery())
        except FileNotFoundError as error:
            self.fail('missing historical context prevents review recovery: ' + str(error))

    def legacy(self, missing_context, outcome='pass', finding=None):
        self.assertEqual(self.consider(), 'handed_off')
        self.report(outcome, [finding] if finding else [])
        self.gate.tick()
        self.assertEqual(self.rows()[0]['state'], 'complete')
        # Model pre-upgrade durable history. This is fixture setup, not recovery:
        # every subsequent recovery operation goes through consider/tick only.
        with self.relay.db() as db:
            claim = json.loads(self.rows()[0]['claim'])
            claim.pop('issue_sources', None)
            if missing_context:
                Path(claim['context_file']).unlink()
            else:
                claim.pop('context_file', None)
                claim.pop('context_sha256', None)
            db.execute('UPDATE team_review SET claim=?', (json.dumps(claim),))
        return self.rows()[0]

    def change_requirement(self):
        self.issue.update(status=lane.READY, assignee_type='agent', assignee_id='developer')
        self.issue['description'] += ' New acceptance requirement.'
        self.issue['revision'] += 1

    def merge_lane(self):
        self.gate.policy['owner'] = 'owner'
        return ApprovedMerge(self.relay, self.github, lambda *_: self.fail('must not send a merge'), settings={
            'owner': 'owner', 'project': 'project', 'acceptance': 'human_acceptance',
            'repository': lane.REPO, 'enabled_at': '2026-11-21T06:30:00Z'})

    def recover(self, missing_context):
        before = self.legacy(missing_context)
        self.change_requirement()
        self.restart()
        consumer = self.merge_lane()
        try:
            self.assertIsNone(consumer.reviewed(self.issue['id']))
        except FileNotFoundError:
            self.fail('missing snapshot must not crash the old-approval check')
        self.assertEqual(self.consider(), 'handed_off')
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.rows()[0], before)
        recovered = json.loads(self.native.runs[0]['handoff_note'])
        self.assertNotEqual(recovered['claim'], json.loads(before['claim'])['claim'])
        self.assertEqual(recovered['head'], lane.HEAD)
        # Across restarts, the legal delivery cannot create another identical claim.
        self.issue.update(status=lane.READY, assignee_id='developer')
        for _ in range(3):
            self.restart()
            self.assertEqual(self.consider(), 'already_claimed')
        self.assertEqual(len(self.native.runs), 2)
        self.assertIsNone(consumer.reviewed(self.issue['id']))
        self.issue.update(status=lane.REVIEW, assignee_id='reviewer')
        self.report()
        self.gate.tick()
        self.assertEqual(self.rows()[1]['state'], 'complete')
        self.assertEqual(self.rows()[0], before)
        self.assertEqual(self.issue['status'], 'human_acceptance')
        self.assertEqual(consumer.reviewed(self.issue['id'])['claim'], recovered['claim'])

    def test_unbound_completed_history_recovers_once_after_restart(self):
        self.recover(False)

    def test_missing_context_completed_history_recovers_once_after_restart(self):
        self.recover(True)

    def recover_finding(self, missing_context):
        finding = {'id': 'old', 'path': 'client.py', 'line': 1, 'severity': 'P1',
                   'trigger': 'retry', 'actual': 'lost', 'expected': 'retained',
                   'evidence': 'client.py:1', 'blocking': True, 'locally_fixable': True}
        before = self.legacy(missing_context, outcome='rework', finding=finding)
        self.change_requirement()
        self.restart()
        self.assertEqual(self.consider(), 'handed_off')
        claim = json.loads(self.native.runs[0]['handoff_note'])
        self.assertEqual(claim['previous'], [finding])
        self.assertEqual(claim['reworks'], 1)
        self.report()  # Silence is not a positive resolution of the old finding.
        self.gate.tick()
        self.assertEqual(self.issue['status'], 'blocked')
        self.assertIn('blocking finding', json.loads(self.rows()[1]['result'])['summary'])
        self.assertEqual(self.rows()[0], before)

    def test_unbound_completed_history_retains_old_finding(self):
        self.recover_finding(False)

    def test_missing_context_completed_history_retains_old_finding(self):
        self.recover_finding(True)

    def test_recovery_preparation_failure_restarts_without_another_claim(self):
        before = self.legacy(True)
        self.change_requirement()
        def unavailable(*_):
            raise OSError('mirror temporarily unavailable')
        self.gate.materializer = unavailable
        try:
            with self.assertRaisesRegex(OSError, 'mirror temporarily unavailable'):
                self.gate.consider(self.issue, self.delivery())
        except AssertionError:
            self.fail('historical record prevented entering a recoverable preparation')
        prepared = json.loads(self.rows()[1]['claim'])
        self.issue['revision'] += 1
        self.restart()
        self.assertEqual(self.consider(), 'handed_off')
        self.assertEqual(json.loads(self.native.runs[0]['handoff_note'])['claim'], prepared['claim'])
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.rows()[0], before)

    def test_missing_historical_context_never_grants_merge_authority(self):
        self.legacy(True)
        consumer = self.merge_lane()
        try:
            self.assertIsNone(consumer.reviewed(self.issue['id']))
        except FileNotFoundError:
            self.fail('missing snapshot must be absence of merge authority, not a perpetual scan error')

    def test_unbound_owner_history_still_requires_owner(self):
        before = self.legacy(False, outcome='owner')
        self.change_requirement()
        self.restart()
        self.assertEqual(self.consider(), 'owner_required')
        self.assertEqual(self.rows(), [before])
        self.assertEqual(len(self.native.runs), 1)

    def test_missing_context_owner_history_still_requires_owner(self):
        before = self.legacy(True, outcome='owner')
        self.change_requirement()
        self.restart()
        self.assertEqual(self.consider(), 'owner_required')
        self.assertEqual(self.rows(), [before])
        self.assertEqual(len(self.native.runs), 1)

    def test_missing_context_inflight_run_must_drain_before_new_claim(self):
        self.assertEqual(self.consider(), 'handed_off')
        claim = json.loads(self.rows()[0]['claim'])
        claim.pop('issue_sources', None)
        note = json.dumps(claim, sort_keys=True, separators=(',', ':'))
        self.native.runs[0]['handoff_note'] = note
        Path(claim['context_file']).unlink()
        with self.relay.db() as db:
            db.execute('UPDATE team_review SET claim=?', (note,))
        self.change_requirement()
        self.restart()
        self.gate.tick()
        self.assertEqual(self.consider(), 'waiting_for_previous')
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]['state'], 'running')
        self.report()
        self.gate.tick()
        self.assertEqual(self.rows()[0]['state'], 'stale')
        self.assertEqual(self.consider(), 'handed_off')
        self.assertEqual(len(self.native.runs), 2)

    def test_unbound_unknown_dispatch_cannot_be_recovered_as_a_new_review(self):
        def unknown(*_):
            raise TimeoutError('dispatch outcome unknown')
        self.native.api = unknown
        with self.assertRaises(TimeoutError):
            self.gate.consider(self.issue, self.delivery())
        with self.relay.db() as db:
            claim = json.loads(self.rows()[0]['claim'])
            for key in ('issue_sources', 'context_file', 'context_sha256'):
                claim.pop(key, None)
            db.execute('UPDATE team_review SET claim=?', (json.dumps(claim),))
        self.change_requirement()
        for _ in range(3):
            self.restart()
            self.gate.tick()
            self.assertEqual(self.consider(), 'waiting_for_previous')
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]['state'], 'uncertain')
        self.assertEqual(self.native.runs, [])
        self.assertEqual(self.native.updates, [])
