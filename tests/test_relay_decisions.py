import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from decisions import DecisionBridge
from relay import Relay,encoded,receipt


class DecisionLoopTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);(self.root/'config').mkdir();(self.root/'state').mkdir()
        self.request={'request_id':'relay-request','summary':'采用简洁 Markdown','reason':'兼容原JSON',
                      'resume_agent':'developer','resume_mode':'relay','relay_job':''}
        self.ask={'key':'format','title':self.request['summary'],'text':self.request['reason'],
                  'about':'只实现 Markdown 导出和测试','options':['同意建议','拒绝','暂缓'],'recommend':0}
        self.issue={'id':'issue','identifier':'TASK-100','workspace_id':'workspace','project_id':'relay-project',
            'status':'decision','assignee_type':'member','assignee_id':'owner','revision':3,'description':'original'}
        self.calls=[]
        rules={'profile':'fixture','workspace_id':'workspace','workspace_slug':'personal','owner_id':'owner'}
        deployment={'project_id':'control','delivery_project_id':'delivery','statuses':{'decision':'decision'},
                    'agents':{'developer':'developer'}}
        self.config={'root':str(self.root),'database':str(self.root/'decisions.db'),'owner_open_id':'owner-open',
            'tenant_id':'tenant','app_id':'app','app_url':'https://example.test',
            'relay_projects':['relay-project'],'relay_config':str(self.root/'config/relay.json')}
        relay_cfg={'database':str(self.root/'relay.db'),'decision_config':str(self.root/'config/decisions.json'),
            'owner_id':'owner','decision_status':'decision','rules':[{'name':'test','source':'owner','types':['new']} ]}
        for name,data in [('config/rules.json',rules),('state/deployment.json',deployment),
                          ('config/decisions.json',self.config),('config/relay.json',relay_cfg)]:
            (self.root/name).write_text(json.dumps(data))
        self.relay=Relay(relay_cfg,native=self)
        self.jid=self.relay.ingest({'source':'owner','type':'new','object':'object','summary':'task','idempotency_key':'one'})['job']
        self.request['relay_job']=self.jid
        self.issue['metadata']={'personal_decision':encoded(self.request)}
        self.relay.change(self.jid,'fixture',issue='issue',run='original-run',consumed_version=1,
            state='owner_wait',data={'owner_request':self.request,'owner_ask':self.ask,'owner_version':1})
        self.bridge=DecisionBridge(self.root/'config/decisions.json',api=self.api,
            lark=lambda *args:{'message_id':'om_card','chat_id':'oc_private'})

    def cli(self,*args):return []

    def api(self,method,path,data=None):
        self.calls.append((method,path,data))
        if method=='PUT':
            self.issue.update(data);self.issue['revision']+=1
        return copy.deepcopy(self.issue)

    def click(self,did,action='approve'):
        return {'header':{'event_type':'card.action.trigger','event_id':'real-callback','app_id':'app'},
            'event':{'host':'im_message','operator':{'open_id':'owner-open','tenant_key':'tenant'},
                'context':{'open_message_id':'om_card','open_chat_id':'oc_private'},
                'action':{'value':{'personal_decision':did,'action':action}}}}

    def apply(self,action='approve'):
        did=self.bridge.enqueue(self.issue);self.assertEqual(self.bridge.accept(self.click(did,action)),'accepted')
        with self.bridge.connect() as db:row=db.execute('SELECT * FROM decisions WHERE id=?',(did,)).fetchone()
        self.bridge.apply(row);return did

    def test_approval_updates_same_issue_without_starting_a_second_agent(self):
        self.apply();updates=[x[2] for x in self.calls if x[0]=='PUT']
        self.assertTrue(updates[-1]['suppress_run']);self.assertNotIn('assignee_id',updates[-1])
        self.relay.poll_owner(self.relay.get(self.jid));job=self.relay.get(self.jid)
        self.assertEqual(job['issue'],'issue');self.assertEqual(job['state'],'queued')
        self.assertEqual(job['phase'],'develop')
        self.assertEqual(json.loads(job['data'])['answers'][0]['event_id'],'real-callback')

    def test_duplicate_callback_cannot_resume_twice(self):
        did=self.apply();self.assertEqual(self.bridge.accept(self.click(did)),'duplicate')
        self.relay.poll_owner(self.relay.get(self.jid))
        # Ordinary ticks no longer poll the completed waiting state.
        self.assertEqual(self.relay.get(self.jid)['state'],'queued')
        self.assertEqual(len(json.loads(self.relay.get(self.jid)['data'])['answers']),1)

    def test_defer_keeps_same_job_waiting_without_repeating_or_running(self):
        self.apply('defer');self.relay.poll_owner(self.relay.get(self.jid))
        self.assertEqual(self.relay.get(self.jid)['state'],'owner_wait')
        self.assertFalse(any(c[0]=='PUT' for c in self.calls))

    def test_reject_cancels_original_job(self):
        self.apply('reject');self.relay.poll_owner(self.relay.get(self.jid))
        self.assertEqual(self.relay.get(self.jid)['state'],'cancelled')

    def test_new_input_after_applied_rejection_cannot_reopen_the_issue(self):
        self.apply('reject')
        before = list(self.calls)
        self.relay.ingest({'source': 'owner', 'type': 'new', 'object': 'object',
                           'summary': 'late input', 'idempotency_key': 'late'})
        self.relay.poll_owner(self.relay.get(self.jid))
        self.assertEqual(self.issue['status'], 'cancelled')
        self.assertEqual(self.calls, before)
        self.assertEqual(self.relay.get(self.jid)['state'], 'blocked')

    def test_late_input_never_overrides_an_unconfirmed_decision_write(self):
        did = self.apply()
        with self.bridge.connect() as db:
            db.execute("UPDATE decisions SET state='uncertain' WHERE id=?", (did,))
        before = list(self.calls)
        self.relay.ingest({'source': 'owner', 'type': 'new', 'object': 'object',
                           'summary': 'late input', 'idempotency_key': 'late'})
        self.relay.poll_owner(self.relay.get(self.jid))
        self.assertEqual(self.calls, before)
        self.assertEqual(self.relay.get(self.jid)['state'], 'uncertain')

    def test_changed_event_version_invalidates_old_card(self):
        did=self.bridge.enqueue(self.issue)
        self.relay.ingest({'source':'owner','type':'new','object':'object','summary':'new scope','idempotency_key':'two'})
        self.assertEqual(self.bridge.accept(self.click(did)),'accepted')
        with self.bridge.connect() as db:row=db.execute('SELECT * FROM decisions WHERE id=?',(did,)).fetchone()
        self.bridge.apply(row)
        with self.bridge.connect() as db:state=db.execute('SELECT state FROM decisions WHERE id=?',(did,)).fetchone()[0]
        self.assertEqual(state,'stale');self.assertFalse(any(c[0]=='PUT' for c in self.calls))

    def test_rebinding_request_to_another_job_is_rejected(self):
        changed=copy.deepcopy(self.issue)
        request={**self.request,'relay_job':'00000000-0000-0000-0000-000000000000'}
        changed['metadata']['personal_decision']=encoded(request)
        with self.assertRaisesRegex(ValueError,'original_issue'):self.bridge.enqueue(changed)

    def test_foreign_operator_and_other_original_card_are_rejected(self):
        did=self.bridge.enqueue(self.issue);event=self.click(did)
        event['event']['operator']['open_id']='other';self.assertEqual(self.bridge.accept(event),'forbidden')
        event=self.click(did);event['event']['context']['open_message_id']='om_other'
        self.assertEqual(self.bridge.accept(event),'forbidden')

    def test_structured_proposal_supported_but_arbitrary_multi_option_is_not(self):
        value={'outcome':'done','summary':'waiting','ask':[self.ask]}
        self.assertEqual(receipt('```agent-autoloop\n'+encoded(value)+'\n```')['ask'][0]['key'],'format')
        value['ask'][0]['options']=['option A','option B']
        with self.assertRaisesRegex(ValueError,'three_action'):receipt('```agent-autoloop\n'+encoded(value)+'\n```')


if __name__=='__main__':unittest.main()
