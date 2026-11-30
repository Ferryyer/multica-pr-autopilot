import copy
import json
from pathlib import Path
import tempfile
import unittest

from decisions import DecisionBridge, decision_payload, render_card


class DecisionsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'config').mkdir()
        (self.root / 'state').mkdir()
        rules = {'profile': 'fixture', 'workspace_id': 'personal', 'workspace_slug': 'personal', 'owner_id': 'owner'}
        deployment = {'project_id': 'control', 'delivery_project_id': 'delivery', 'statuses': {'decision': 'decision'},
                      'agents': {'developer': 'developer-agent', 'ops': 'ops-agent', 'researcher': 'research-agent'}}
        config = {'root': str(self.root), 'database': str(self.root / 'decisions.sqlite3'),
                  'owner_open_id': 'ou_owner', 'tenant_id': 'tenant', 'app_id': 'app', 'app_url': 'https://example.test'}
        for path, data in [('config/rules.json', rules), ('state/deployment.json', deployment), ('config/decisions.json', config)]:
            (self.root / path).write_text(json.dumps(data))
        self.config_file = self.root / 'config/decisions.json'
        self.request = {'request_id': 'request-1', 'summary': '采用已准备好的修复',
                        'reason': '修复与核验材料见工单', 'resume_agent': 'developer'}
        self.issue = {'id': 'issue', 'identifier': 'TASK-1', 'workspace_id': 'personal', 'project_id': 'delivery',
                      'status': 'decision', 'assignee_type': 'member', 'assignee_id': 'owner', 'revision': 3,
                      'description': '原始需求', 'metadata': {'personal_decision': json.dumps(self.request)}}
        self.calls, self.sent = [], []
        self.fail_send = False
        self.fail_update = False
        self.bridge = DecisionBridge(self.config_file, api=self.api, lark=self.lark)

    def api(self, method, path, data=None):
        self.calls.append((method, path, data))
        if method == 'PUT':
            if self.fail_update:
                raise TimeoutError('write response unknown')
            assert data['expected_revision'] == self.issue['revision']
            self.issue.update(data)
            self.issue['revision'] += 1
            return self.issue
        if '?' in path:
            return {'issues': []}
        return copy.deepcopy(self.issue)

    def lark(self, args, payload):
        self.sent.append((args, payload))
        if self.fail_send:
            raise TimeoutError('send response unknown')
        return {'message_id': 'om_card', 'chat_id': 'oc_direct'}

    def row(self, did):
        with self.bridge.connect() as db:
            return db.execute('SELECT * FROM decisions WHERE id=?', (did,)).fetchone()

    def event(self, did, action='approve'):
        return {'header': {'event_type': 'card.action.trigger', 'event_id': 'event', 'app_id': 'app'},
                'event': {'host': 'im_message', 'operator': {'open_id': 'ou_owner', 'tenant_key': 'tenant'},
                          'context': {'open_message_id': 'om_card', 'open_chat_id': 'oc_direct'},
                          'action': {'value': {'personal_decision': did, 'action': action}}}}

    def test_card_send_is_direct_and_idempotent(self):
        did = self.bridge.enqueue(self.issue)
        self.assertEqual(self.bridge.enqueue(self.issue), did)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('--user-id', self.sent[0][0])
        self.assertNotIn('--chat-id', self.sent[0][0])
        self.assertEqual(self.row(did)['state'], 'pending')

    def test_scope_and_resume_route_are_restricted(self):
        for field, value in [('workspace_id', 'other'), ('project_id', 'other'), ('assignee_id', 'other'), ('status', 'done')]:
            changed = copy.deepcopy(self.issue)
            changed[field] = value
            with self.assertRaises(ValueError):
                self.bridge.enqueue(changed)
        self.request['resume_agent'] = 'ops'
        self.issue['metadata']['personal_decision'] = json.dumps(self.request)
        with self.assertRaises(ValueError):
            self.bridge.enqueue(self.issue)
        self.assertFalse(self.sent)

    def test_callback_checks_owner_tenant_app_original_card_and_action(self):
        did = self.bridge.enqueue(self.issue)
        mutations = [(['event', 'operator', 'open_id'], 'ou_other'),
                     (['event', 'operator', 'tenant_key'], 'other'),
                     (['header', 'app_id'], 'other'), (['header', 'event_id'], ''),
                     (['event', 'context', 'open_message_id'], 'om_other'),
                     (['event', 'context', 'open_chat_id'], 'oc_other'),
                     (['event', 'action', 'value', 'action'], 'execute-command')]
        for keys, value in mutations:
            event = self.event(did)
            target = event
            for key in keys[:-1]:
                target = target[key]
            target[keys[-1]] = value
            self.assertEqual(self.bridge.accept(event), 'forbidden')
        self.assertEqual(self.row(did)['state'], 'pending')
        self.assertFalse(self.calls)

    def test_callback_durable_before_remote_mutation_and_conflicting_replay_ignored(self):
        did = self.bridge.enqueue(self.issue)
        self.assertEqual(self.bridge.accept(self.event(did)), 'accepted')
        self.assertFalse(self.calls)
        self.assertEqual(self.bridge.accept(self.event(did, 'reject')), 'duplicate')
        self.assertEqual(self.row(did)['action'], 'approve')

    def test_approval_atomic_revision_check_and_scoped_resume(self):
        did = self.bridge.enqueue(self.issue)
        self.bridge.accept(self.event(did))
        self.bridge.apply(self.row(did))
        writes = [c[2] for c in self.calls if c[0] == 'PUT']
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]['expected_revision'], 3)
        self.assertEqual(writes[0]['assignee_id'], 'developer-agent')
        self.assertEqual(writes[0]['status'], 'todo')
        self.assertTrue(writes[0]['description'].startswith('原始需求'))
        self.assertIn(self.request['summary'], writes[0]['description'])
        self.assertEqual(self.row(did)['state'], 'applied')

    def test_changed_revision_or_metadata_cannot_apply_stale_approval(self):
        for change in ['revision', 'metadata']:
            with self.subTest(change=change):
                self.setUp()
                did = self.bridge.enqueue(self.issue)
                self.bridge.accept(self.event(did))
                if change == 'revision':
                    self.issue['revision'] += 1
                else:
                    self.issue['metadata']['personal_decision'] = 'changed'
                self.bridge.apply(self.row(did))
                self.assertEqual(self.row(did)['state'], 'stale')
                self.assertFalse(any(c[0] == 'PUT' for c in self.calls))

    def test_unknown_send_receipt_never_resends(self):
        self.fail_send = True
        with self.assertRaises(TimeoutError):
            self.bridge.enqueue(self.issue)
        self.bridge.enqueue(self.issue)
        self.assertEqual(len(self.sent), 1)
        with self.bridge.connect() as db:
            self.assertEqual(db.execute('SELECT state FROM decisions').fetchone()[0], 'uncertain')

    def test_unknown_issue_write_is_not_retried_after_restart(self):
        did = self.bridge.enqueue(self.issue)
        self.bridge.accept(self.event(did))
        self.fail_update = True
        self.bridge.apply(self.row(did))
        self.assertEqual(self.row(did)['state'], 'uncertain')
        self.bridge = DecisionBridge(self.config_file, api=self.api, lark=self.lark)
        self.bridge.step()
        self.assertEqual(len([c for c in self.calls if c[0] == 'PUT']), 1)

    def test_interrupted_write_is_not_replayed(self):
        did = self.bridge.enqueue(self.issue)
        self.bridge._set(did, state='applying')
        self.bridge = DecisionBridge(self.config_file, api=self.api, lark=self.lark)
        self.assertEqual(self.row(did)['state'], 'uncertain')
        self.bridge.step()
        self.assertFalse(any(c[0] == 'PUT' for c in self.calls))

    def test_expired_callback_rejected(self):
        did = self.bridge.enqueue(self.issue)
        self.bridge._set(did, expires=0)
        self.assertEqual(self.bridge.accept(self.event(did)), 'expired')
        self.assertFalse(self.calls)

    def test_defer_does_not_start_task(self):
        did = self.bridge.enqueue(self.issue)
        self.bridge.accept(self.event(did, 'defer'))
        self.bridge.apply(self.row(did))
        self.assertFalse(any(c[0] == 'PUT' for c in self.calls))
        self.assertEqual(self.issue['status'], 'decision')

    def test_reject_closes_without_dispatch(self):
        did = self.bridge.enqueue(self.issue)
        self.bridge.accept(self.event(did, 'reject'))
        self.bridge.apply(self.row(did))
        self.assertEqual(self.issue['status'], 'cancelled')
        self.assertNotIn('assignee_type', next(c[2] for c in self.calls if c[0] == 'PUT'))

    def test_connection_test_never_dispatches_paid_task(self):
        self.request.update(test=True, resume_agent='none')
        self.issue['metadata']['personal_decision'] = json.dumps(self.request)
        did = self.bridge.enqueue(self.issue)
        self.bridge.accept(self.event(did))
        self.bridge.apply(self.row(did))
        self.assertTrue(self.issue['suppress_run'])
        self.assertEqual(self.issue['status'], 'done')

    def test_card_has_one_primary_three_actions_and_escapes_untrusted_text(self):
        self.request['summary'] = '<at id=all></at> [misleading](https://evil.test)'
        self.issue['metadata']['personal_decision'] = json.dumps(self.request)
        did = self.bridge.enqueue(self.issue)
        card = render_card(self.row(did))
        self.assertEqual(card['schema'], '2.0')
        self.assertFalse(card['config']['enable_forward'])
        self.assertEqual(len(card['body']['elements']), 3)
        buttons = [c['elements'][0] for c in card['body']['elements'][2]['columns']]
        self.assertEqual(sum(b['type'] == 'primary_filled' for b in buttons), 1)
        self.assertEqual(len(buttons), 3)
        self.assertNotIn('<at', json.dumps(card))

    def test_metadata_requires_concrete_request(self):
        self.issue['metadata'] = {'personal_decision': '{"summary":"do something"}'}
        with self.assertRaises(ValueError):
            decision_payload(self.issue)


if __name__ == '__main__':
    unittest.main()
