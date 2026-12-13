"""Behavioral regressions for scope changes across the real review/merge lanes."""
import copy
import hashlib
import json
import unittest
from urllib.error import HTTPError

import test_team_review as lane
import test_review_evidence as evidence
VERSION, TARGETS = evidence.VERSION, evidence.TARGETS
import test_approved_merge as merges
from team_review import TeamReview


class LifecycleTests(unittest.TestCase):
    setUp = lane.Tests.setUp
    github = lane.Tests.github
    delivery = lane.Tests.delivery
    dispatch = evidence.EvidenceTests.dispatch
    submit = evidence.EvidenceTests.submit

    def rows(self):
        with self.relay.db() as db:
            return [dict(r) for r in db.execute('SELECT * FROM team_review ORDER BY rowid')]

    def restart(self):
        self.gate = TeamReview(self.relay, self.github, lambda *_: '/trusted/snapshot.git')

    def edit(self, field='description'):
        self.issue[field] += ' Additional requirement.'
        self.issue['revision'] += 1

    def prepare_failure(self):
        self.gate.policy['projects']['project']['evidence_protocol'] = {'version': VERSION, 'targets': copy.deepcopy(TARGETS)}
        def unavailable(*_):
            raise OSError('mirror temporarily unavailable')
        self.gate.materializer = unavailable
        with self.assertRaises(OSError):
            self.gate.consider(self.issue, self.delivery())
        return json.loads(self.rows()[0]['claim'])

    def complete_run(self):
        self.native.runs[0].update(status='completed', result={'output': '```pr-review\n' + json.dumps(self.value) + '\n```'})

    def fresh_receipt(self):
        self.claim = json.loads(self.native.runs[0]['handoff_note'])
        self.value.update({k: self.claim[k] for k in ('claim', 'base', 'head')})
        self.value['evidence']['context_sha256'] = self.claim['context_sha256']
        for req in self.value['evidence']['requirements']:
            field = req['origin']['source']
            quote = self.issue[field]
            req['origin'].update(start=0, end=len(quote), quote=quote)

    def test_revision_only_prepare_retries_same_claim_after_restart(self):
        first = self.prepare_failure()
        self.issue['revision'] += 1
        self.restart()
        try:
            self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'handed_off')
        except ValueError as error:
            self.fail('source-identical preparation could not resume: ' + str(error))
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'ignored')
        second = json.loads(self.native.runs[0]['handoff_note'])
        self.assertEqual(first['claim'], second['claim'])
        self.assertEqual(first['evidence_contract'], second['evidence_contract'])
        self.assertEqual(len(self.rows()), 1)

    def test_preparing_new_description_gets_new_deduplicated_claim(self):
        first = self.prepare_failure()
        self.edit()
        self.restart()
        try:
            self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'stale')
        except ValueError as error:
            self.fail('changed source left preparation stuck: ' + str(error))
        self.assertEqual(self.native.updates, [])
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'handed_off')
        second = json.loads(self.native.runs[0]['handoff_note'])
        self.assertNotEqual(first['claim'], second['claim'])
        self.assertEqual(self.rows()[0]['state'], 'stale')
        self.assertEqual(len(self.rows()), 2)

    def test_source_changes_during_materialize_cannot_dispatch(self):
        self.prepare_failure()
        def materializer(*_):
            self.edit('title')
            return '/trusted/snapshot.git'
        self.gate.materializer = materializer
        try:
            self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'stale')
        except ValueError as error:
            self.fail('changed source left preparation stuck: ' + str(error))
        self.assertEqual(self.native.updates, [])
        self.restart()
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'handed_off')

    def test_running_old_receipt_cannot_advance_and_same_head_can_review_once(self):
        self.dispatch()
        self.edit()
        self.submit()
        self.assertNotIn('human_acceptance', [p['status'] for p in self.native.updates])
        self.assertEqual(self.issue['status'], lane.READY)
        self.assertEqual(self.rows()[0]['state'], 'stale')
        self.assertEqual(json.loads(self.rows()[0]['result'])['claim'], self.claim['claim'])
        self.restart()
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'handed_off')
        self.fresh_receipt()
        self.submit()
        self.assertEqual(self.issue['status'], 'human_acceptance')
        self.issue.update(status=lane.READY, assignee_id='developer')
        for _ in range(3):
            self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'already_claimed')
        self.assertEqual(len(self.native.runs), 2)
        self.assertEqual(len(self.rows()), 2)

    def test_active_review_drains_before_new_scope_can_dispatch(self):
        self.dispatch()
        self.edit('title')
        self.gate.tick()
        self.issue.update(status=lane.READY, assignee_id='developer')
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'waiting_for_previous')
        self.assertEqual(len(self.native.runs), 1)
        self.issue.update(status=lane.REVIEW, assignee_id='reviewer')
        self.submit()
        self.assertEqual(self.rows()[0]['state'], 'stale')
        self.assertEqual(self.issue['status'], lane.READY)

    def test_result_intent_source_change_after_conflict_never_applies_old_pass(self):
        self.dispatch()
        self.issue['assignee_id'] = 'reviewer'
        self.complete_run()
        self.native.result_conflict = True
        self.gate.tick()
        self.assertEqual(self.rows()[0]['state'], 'result_intent')
        self.edit()
        self.restart()
        self.gate.tick()
        self.gate.tick()
        self.assertEqual(self.rows()[0]['state'], 'stale')
        self.assertEqual(self.issue['status'], lane.READY)
        self.assertNotIn('human_acceptance', [p['status'] for p in self.native.updates])

    def test_result_intent_revision_only_conflict_retries_once(self):
        self.dispatch()
        self.issue['assignee_id'] = 'reviewer'
        self.complete_run()
        self.native.result_conflict = True
        self.gate.tick()
        self.restart()
        self.gate.tick()
        self.gate.tick()
        self.assertEqual([p['status'] for p in self.native.updates], [lane.REVIEW, 'human_acceptance'])
        self.assertEqual(self.rows()[0]['state'], 'complete')

    def test_lost_pass_response_then_edited_scope_is_not_confirmed_complete(self):
        self.dispatch()
        self.complete_run()
        self.native.uncertain = True
        self.gate.tick()
        self.assertEqual(self.rows()[0]['state'], 'result_intent')
        self.edit()
        self.restart()
        self.gate.tick()
        self.assertEqual(self.rows()[0]['state'], 'stale')
        self.assertEqual(len(self.native.updates), 2)

    def test_edit_between_issue_read_and_result_write_is_rechecked(self):
        self.dispatch()
        self.complete_run()
        original = self.gate.still_current
        calls = []
        def github_read(claim):
            calls.append(1)
            if len(calls) == 2:
                self.edit()
            return original(claim)
        self.gate.still_current = github_read
        self.gate.tick()
        self.gate.tick()
        self.assertNotIn('human_acceptance', [p['status'] for p in self.native.updates])
        self.assertEqual(self.rows()[0]['state'], 'stale')

    def test_source_stale_return_conflict_recovers_without_duplicate_review(self):
        self.dispatch()
        self.edit()
        self.complete_run()
        self.native.result_conflict = True
        self.gate.tick()
        self.restart()
        self.gate.tick()
        self.gate.tick()
        self.assertEqual(self.issue['status'], lane.READY)
        self.assertEqual(self.rows()[0]['state'], 'stale')
        self.assertEqual(len(self.native.updates), 2)
        self.assertTrue(self.native.updates[-1]['suppress_run'])

    def test_definite_dispatch_conflict_can_retry_same_claim(self):
        self.gate.policy['projects']['project']['evidence_protocol'] = {'version': VERSION, 'targets': copy.deepcopy(TARGETS)}
        self.native.result_conflict = True
        with self.assertRaises(HTTPError):
            self.gate.consider(self.issue, self.delivery())
        first = json.loads(self.rows()[0]['claim'])
        self.restart()
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'handed_off')
        self.assertEqual(json.loads(self.native.runs[0]['handoff_note'])['claim'], first['claim'])
        self.assertEqual(len(self.native.runs), 1)

    def test_unknown_dispatch_without_matching_run_stays_protected(self):
        self.gate.policy['projects']['project']['evidence_protocol'] = {'version': VERSION, 'targets': copy.deepcopy(TARGETS)}
        api = self.native.api
        def timeout(*_):
            raise TimeoutError('write outcome unknown')
        self.native.api = timeout
        with self.assertRaises(TimeoutError):
            self.gate.consider(self.issue, self.delivery())
        self.native.api = api
        self.edit()
        self.restart()
        self.gate.tick()
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'waiting_for_previous')
        self.assertEqual(self.rows()[0]['state'], 'uncertain')
        self.assertEqual(self.native.updates, [])

    def test_superseded_result_retains_blockers_in_next_same_head_claim(self):
        self.dispatch()
        finding = {'id': 'old', 'path': 'client.py', 'line': 1, 'severity': 'P1', 'trigger': 'retry',
                   'actual': 'lost', 'expected': 'retained', 'evidence': 'client.py:1', 'blocking': True, 'locally_fixable': True}
        self.value.update(outcome='rework', findings=[finding])
        self.value['evidence']['readiness'] = 'gaps'
        self.edit()
        self.submit()
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'handed_off')
        self.fresh_receipt()
        self.assertEqual(self.claim['previous'], [finding])
        self.value.update(outcome='pass', findings=[], resolved=[])
        self.submit()
        self.assertEqual(self.issue['status'], 'blocked')
        self.assertIn('blocking finding', self.result['summary'])

    def test_owner_outcome_cannot_be_bypassed_by_editing_requirements(self):
        self.dispatch()
        self.value['outcome'] = 'owner'
        self.value['evidence']['readiness'] = 'gaps'
        self.edit()
        self.submit()
        self.issue.update(status=lane.READY, assignee_id='developer')
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'owner_required')
        self.assertEqual(len(self.native.runs), 1)

    def test_legacy_inflight_context_protects_new_requirements_without_v1_receipt(self):
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'handed_off')
        claim = json.loads(self.native.runs[0]['handoff_note'])
        # Emulate a persisted v0 claim predating the lifecycle patch.
        claim.pop('issue_sources', None)
        self.native.runs[0]['handoff_note'] = json.dumps(claim, sort_keys=True, separators=(',', ':'))
        with self.relay.db() as db:
            db.execute('UPDATE team_review SET claim=?', (self.native.runs[0]['handoff_note'],))
        self.value = {k: claim[k] for k in ('claim', 'base', 'head')}
        self.value.update(outcome='pass', summary='legacy review', findings=[], resolved=[])
        self.edit()
        self.complete_run()
        self.restart()
        self.gate.tick()
        self.assertNotIn('human_acceptance', [p['status'] for p in self.native.updates])
        self.assertEqual(self.rows()[0]['state'], 'stale')

    def test_five_column_key_migration_preserves_run_and_allows_new_scope(self):
        self.dispatch()
        before = self.rows()[0]
        with self.relay.db() as db:
            db.execute('DROP TABLE team_review')
            db.execute("""CREATE TABLE team_review (
                repository TEXT, pr INTEGER, base_ref TEXT, base TEXT, head TEXT, issue TEXT,
                state TEXT, claim TEXT, run TEXT, result TEXT,
                PRIMARY KEY(repository,pr,base_ref,base,head), UNIQUE(claim))""")
            db.execute('INSERT INTO team_review VALUES(?,?,?,?,?,?,?,?,?,?)', tuple(before.values()))
        self.restart()
        self.assertEqual(self.rows()[0], before)
        self.edit()
        self.submit()
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'handed_off')
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(json.loads(self.rows()[0]['claim'])['claim'], self.claim['claim'])

    def test_original_legacy_schema_migration_keeps_inflight_handoff_bytes(self):
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'handed_off')
        claim = json.loads(self.native.runs[0]['handoff_note'])
        claim.pop('issue_sources', None)
        note = json.dumps(claim, sort_keys=True, separators=(',', ':'))
        self.native.runs[0]['handoff_note'] = note
        with self.relay.db() as db:
            row = dict(db.execute('SELECT * FROM team_review').fetchone())
            db.execute('DROP TABLE team_review')
            db.execute("""CREATE TABLE team_review (
                repository TEXT, pr INTEGER, base TEXT, head TEXT, issue TEXT,
                state TEXT, claim TEXT, run TEXT, result TEXT,
                PRIMARY KEY(repository,pr,head), UNIQUE(claim))""")
            db.execute('INSERT INTO team_review VALUES(?,?,?,?,?,?,?,?,?)',
                       (row['repository'], row['pr'], row['base'], row['head'], row['issue'],
                        row['state'], note, row['run'], row['result']))
        self.restart()
        self.assertEqual(self.rows()[0]['claim'], note)
        self.value = {k: claim[k] for k in ('claim', 'base', 'head')}
        self.value.update(outcome='pass', summary='unchanged legacy review', findings=[], resolved=[])
        self.submit()
        self.assertEqual(self.issue['status'], 'human_acceptance')
        self.assertEqual(self.rows()[0]['state'], 'complete')

    def test_overlapping_preparation_cannot_replace_winning_context_or_dispatch(self):
        self.prepare_failure()
        self.restart()
        other = TeamReview(self.relay, self.github, lambda *_: '/trusted/snapshot.git')
        original = self.gate.review_context
        contexts = []
        def overlap(issue, claim):
            context = original(issue, claim)
            contexts.append(context)
            # A second controller observes a harmless newer discussion revision,
            # wins the same durable claim, and dispatches before this one resumes.
            self.issue['revision'] += 1
            self.native.comments.append({'id': 'new', 'issue_id': self.issue['id'],
                                         'author_type': 'member', 'content': 'Status update'})
            self.assertEqual(other.consider(self.issue, self.delivery()), 'handed_off')
            return context
        self.gate.review_context = overlap
        try:
            self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'waiting_for_previous')
        except ValueError as error:
            self.fail('overlapping source-identical preparation could not resume: ' + str(error))
        self.assertEqual(len(self.native.runs), 1)
        winning = json.loads(self.native.runs[0]['handoff_note'])
        self.assertNotEqual(winning['context_sha256'], contexts[0]['context_sha256'])
        from pathlib import Path
        self.assertEqual(hashlib.sha256(Path(winning['context_file']).read_bytes()).hexdigest(), winning['context_sha256'])
        self.assertEqual(json.loads(self.rows()[0]['claim']), winning)

    def test_reverting_source_cannot_loop_back_to_an_already_reviewed_scope(self):
        self.dispatch()
        original = self.issue['description']
        self.edit()
        self.submit()
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'handed_off')
        self.fresh_receipt()
        self.submit()
        self.issue.update(status=lane.READY, assignee_id='developer', description=original)
        self.issue['revision'] += 1
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'already_claimed')
        self.assertEqual(len(self.native.runs), 2)

    def test_scope_retirement_does_not_overwrite_a_newer_review_run(self):
        self.dispatch()
        self.edit()
        self.complete_run()
        self.native.runs.insert(0, {'id': 'another-review', 'agent_id': 'reviewer', 'status': 'queued'})
        self.gate.tick()
        self.assertEqual(self.issue['status'], lane.REVIEW)
        self.assertEqual(len(self.native.updates), 1)
        self.assertEqual(self.rows()[0]['state'], 'uncertain')

    def test_description_edit_at_result_cas_cannot_be_retried_as_pass(self):
        self.dispatch()
        self.complete_run()
        api = self.native.api
        conflicts = []
        def race(method, path, patch):
            if patch['status'] == 'human_acceptance' and not conflicts:
                conflicts.append(1)
                self.edit()
                raise HTTPError(path, 409, 'description changed at CAS', None, None)
            return api(method, path, patch)
        self.native.api = race
        self.gate.tick()
        self.assertEqual(self.rows()[0]['state'], 'result_intent')
        self.restart()
        self.gate.tick()
        self.assertNotIn('human_acceptance', [p['status'] for p in self.native.updates])
        self.assertEqual(self.rows()[0]['state'], 'stale')

    def test_unknown_scope_retirement_response_reconciles_without_replay(self):
        self.dispatch()
        self.edit()
        self.complete_run()
        self.native.uncertain = True
        self.gate.tick()
        self.assertEqual(self.rows()[0]['state'], 'scope_stale')
        self.assertEqual(self.issue['status'], lane.READY)
        self.restart()
        self.gate.tick()
        self.gate.tick()
        self.assertEqual(len(self.native.updates), 2)
        self.assertEqual(self.rows()[0]['state'], 'stale')

    def test_preupgrade_legacy_preparing_claim_finishes_under_new_configuration(self):
        def unavailable(*_):
            raise OSError('mirror temporarily unavailable')
        self.gate.materializer = unavailable
        with self.assertRaises(OSError):
            self.gate.consider(self.issue, self.delivery())
        with self.relay.db() as db:
            first = json.loads(db.execute('SELECT claim FROM team_review').fetchone()['claim'])
            first.pop('issue_sources', None)
            db.execute('UPDATE team_review SET claim=?', (json.dumps(first),))
        self.issue['revision'] += 1
        self.gate.policy['projects']['project']['evidence_protocol'] = {'version': 'future'}
        self.restart()
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), 'handed_off')
        current = json.loads(self.native.runs[0]['handoff_note'])
        self.assertEqual(current['claim'], first['claim'])
        self.assertNotIn('evidence_contract', current)
        self.value = {k: current[k] for k in ('claim', 'base', 'head')}
        self.value.update(outcome='pass', summary='legacy static review', findings=[], resolved=[])
        self.submit()
        self.assertEqual(self.issue['status'], 'human_acceptance')


class MergeLifecycleTests(unittest.TestCase):
    add_review = merges.Tests.add_review
    github = merges.Tests.github
    merge = merges.Tests.merge
    approve = merges.Tests.approve

    def setUp(self):
        merges.Tests.setUp(self)
        self.issue = self.native.issues[merges.ISSUE]
        self.issue.update(title='Original title', description='Original requirement')
        # Frozen v1 source, as written by the dispatch lane (no receipt changes).
        with self.relay.db() as db:
            row = db.execute('SELECT claim, result FROM team_review').fetchone()
            claim = json.loads(row['claim'])
            claim['evidence_contract'] = {'version': VERSION, 'sources': {
                k: hashlib.sha256(self.issue[k].encode()).hexdigest() for k in ('title', 'description')}}
            result = json.loads(row['result'])
            # These tests isolate source changes from the independent delivery gate.
            result['evidence'] = {'readiness': 'ready'}
            db.execute('UPDATE team_review SET claim=?, result=?', (json.dumps(claim), json.dumps(result)))
        self.approve()

    def test_old_owner_approval_cannot_merge_changed_description(self):
        self.issue['description'] += ' New requirement'
        self.issue['revision'] += 1
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([], []))

    def test_changed_scope_during_checks_cannot_merge(self):
        checks = self.lane.checks_green
        def change(spec):
            self.issue['title'] += ' Edited'
            self.issue['revision'] += 1
            return checks(spec)
        self.lane.checks_green = change
        self.lane.tick()
        self.assertEqual(self.merges, [])

    def test_unknown_merge_response_does_not_close_changed_requirement(self):
        def lose_response(*args):
            self.merge(*args)
            self.issue['description'] += ' New requirement'
            self.issue['revision'] += 1
            raise TimeoutError('merge response lost')
        self.lane.merge = lose_response
        self.lane.tick()
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([18], []))

    def test_comment_revision_only_does_not_revoke_owner_approval(self):
        self.issue['revision'] += 1
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([18], [merges.ISSUE]))

    def test_legacy_sent_intent_recovers_verified_scope_without_remerging(self):
        def lose_response(*args):
            self.merge(*args)
            raise TimeoutError('merge response lost')
        self.lane.merge = lose_response
        self.lane.tick()
        with self.relay.db() as db:
            row = db.execute('SELECT spec FROM approved_project_merges').fetchone()
            spec = json.loads(row['spec'])
            spec.pop('issue_sources', None)
            db.execute('UPDATE approved_project_merges SET spec=?', (json.dumps(spec),))
        self.lane.tick()
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([18], [merges.ISSUE]))

    def test_missing_legacy_binding_cannot_grant_merge_authority(self):
        with self.relay.db() as db:
            claim = json.loads(db.execute('SELECT claim FROM team_review').fetchone()['claim'])
            claim.pop('issue_sources', None)
            claim.pop('evidence_contract', None)
            db.execute('UPDATE team_review SET claim=?', (json.dumps(claim),))
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([], []))

    def test_new_same_head_review_still_requires_new_owner_approval(self):
        self.check['pull_requests'] = [{'number': 19, 'head': {'sha': merges.HEAD}}]
        self.add_review(merges.ISSUE, 19, merges.TARGET, checks=[{'id': 42}],
                        title='Original title', description='New requirement')
        self.native.events[merges.ISSUE][0].update(id='new-acceptance', created_at='2026-11-21T06:33:00Z')
        self.lane.tick()
        self.assertEqual(self.merges, [])
        self.approve(id='new-owner-approval', created_at='2026-11-21T06:34:00Z')
        self.lane.tick()
        self.assertEqual((self.merges, self.native.writes), ([19], [merges.ISSUE]))
