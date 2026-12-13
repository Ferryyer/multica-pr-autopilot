import copy
import json
from pathlib import Path
import tempfile
import unittest

from feishu_tasks import TaskIngress
from relay import Relay


class NativeFixture:
    def cli(self,*args):return {'identifier':'TASK-100'}


class IngressTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        root=Path(self.temp.name)
        self.relay=Relay({'database':str(root/'relay.db'),'rules':[{
            'name':'personal','source':'feishu-owner','types':['task.new','task.followup']}]},NativeFixture())
        self.config={'database':str(root/'tasks.db'),'source':'feishu-owner','owner_open_id':'owner',
                     'tenant_id':'tenant','app_id':'app','app_url':'https://example.test'}
        p=root/'config.json';p.write_text(json.dumps(self.config));self.config_file=p
        self.sent=[]
        def send(args,body):
            self.sent.append((args,body));return {'message_id':'om_reply','chat_id':'oc_private'}
        self.worker=TaskIngress(p,relay=self.relay,lark=send)
        self.event={'header':{'event_id':'event','event_type':'im.message.receive_v1','tenant_key':'tenant','app_id':'app'},
            'event':{'sender':{'sender_type':'user','tenant_key':'tenant','sender_id':{'open_id':'owner'}},
                     'message':{'message_id':'om_task','chat_id':'oc_private','chat_type':'p2p','message_type':'text',
                                'content':json.dumps({'text':'派任务 为个人简报增加 Markdown 导出'})}}}

    def change(self,text,mid='om_next',eid='next'):
        event=copy.deepcopy(self.event);event['header']['event_id']=eid
        event['event']['message'].update(message_id=mid,content=json.dumps({'text':text}))
        return event

    def test_callback_is_durable_and_does_not_call_network_or_dispatch(self):
        self.assertTrue(self.worker.accept(self.event))
        self.assertEqual(self.relay.status()['events'],0);self.assertEqual(self.sent,[])
        self.assertEqual(self.worker.stats()['messages'],{'pending':1})

    def test_only_owner_direct_user_messages_are_admitted(self):
        changes=[('sender','sender_type','app'),('message','chat_type','group')]
        for target,key,value in changes:
            event=copy.deepcopy(self.event);event['event'][target][key]=value
            self.assertFalse(self.worker.accept(event))
        event=copy.deepcopy(self.event);event['event']['sender']['sender_id']['open_id']='other'
        self.assertFalse(self.worker.accept(event))
        self.assertEqual(self.worker.stats()['messages'],{})

    def test_wrong_tenant_or_app_rejected(self):
        for key in ['tenant_key','app_id']:
            event=copy.deepcopy(self.event);event['header'][key]='other'
            with self.assertRaisesRegex(ValueError,'identity_mismatch'):self.worker.accept(event)

    def test_repeated_message_delivery_creates_one_event_one_task(self):
        self.worker.accept(self.event)
        repeat=copy.deepcopy(self.event);repeat['header']['event_id']='redelivery'
        self.worker.accept(repeat);self.worker.step();self.worker.step()
        self.assertEqual(self.relay.status()['events'],1)
        self.assertEqual(len(self.relay.status()['jobs']),1)

    def test_changed_content_and_event_rebinding_are_rejected(self):
        self.worker.accept(self.event)
        with self.assertRaisesRegex(ValueError,'message_rebinding'):
            self.worker.accept(self.change('派任务 another',mid='om_task',eid='new'))
        with self.assertRaisesRegex(ValueError,'event_rebinding'):
            self.worker.accept(self.change('派任务 another',mid='om_other',eid='event'))

    def create_task(self):
        self.worker.accept(self.event);self.worker.step()
        job=self.relay.status()['jobs'][0];self.relay.change(job['id'],'fixture',issue='issue')
        self.worker.step();return job['id']

    def test_ack_is_only_sent_to_original_owner_private_chat(self):
        self.create_task();self.assertEqual(len(self.sent),1)
        args,body=self.sent[0]
        self.assertEqual(args[args.index('--user-id')+1],'owner')
        self.assertIn('TASK-100',body['text'])

    def test_supplement_reuses_original_job_and_does_not_start_another(self):
        jid=self.create_task()
        self.worker.accept(self.change('补充 TASK-100 保持原有JSON输出兼容'))
        self.worker.step()
        self.assertEqual(self.relay.status()['events'],2)
        self.assertEqual(len(self.relay.status()['jobs']),1)
        self.assertEqual(self.relay.get(jid)['version'],2)

    def test_unknown_or_completed_supplement_cannot_create_a_task(self):
        self.worker.accept(self.change('补充 TASK-999 arbitrary'))
        self.worker.step();self.assertEqual(self.relay.status()['events'],0)

    def test_finishing_between_lookup_and_ingest_cannot_open_a_second_job(self):
        jid = self.create_task()
        lookup = self.worker.task

        def finish(identifier):
            previous = lookup(identifier)
            Relay(self.relay.config, self.relay.native).change(jid, 'fixture', state='done')
            return previous

        self.worker.task = finish
        self.worker.accept(self.change('补充 TASK-100 later input'))
        self.worker.step()
        snapshot = self.relay.status()
        self.assertEqual([job['id'] for job in snapshot['jobs']], [jid])
        self.assertEqual(snapshot['events'], 1)
        self.assertEqual(self.worker.stats()['messages']['rejected'], 1)

    def test_original_binding_rejects_a_replacement_even_on_the_same_lane(self):
        jid = self.create_task()
        previous = self.relay.get(jid)
        self.relay.change(jid, 'fixture', state='cancelled')
        replacement = self.relay.ingest({
            'source': self.config['source'], 'type': 'task.new', 'object': previous['lane'],
            'summary': 'different job', 'idempotency_key': 'replacement',
        })['job']
        self.worker.task = lambda identifier: previous
        self.worker.accept(self.change('补充 TASK-100 only the original job'))
        self.worker.step()
        self.assertEqual(self.relay.status()['events'], 2)
        self.assertEqual(self.relay.get(replacement)['version'], 1)
        self.assertEqual(self.worker.stats()['messages']['rejected'], 1)

    def test_supplement_retry_after_local_commit_is_idempotent(self):
        jid = self.create_task()
        self.worker.accept(self.change('补充 TASK-100 retry scenario'))
        with self.worker.db() as db:
            row = db.execute("SELECT * FROM messages WHERE state='pending'").fetchone()
        outgoing = self.worker.outgoing

        def interrupted(*args):
            raise RuntimeError('simulated interruption')

        self.worker.outgoing = interrupted
        with self.assertRaises(RuntimeError):
            self.worker.process(row)
        self.relay.change(jid, 'fixture', state='done')
        self.worker.outgoing = outgoing
        self.worker.step()
        self.assertEqual(self.worker.stats()['messages'], {'processed': 2})
        self.assertEqual(self.relay.status()['events'], 2)
        self.assertEqual(self.relay.get(jid)['version'], 2)
        with self.worker.db() as db:
            replies = list(db.execute("SELECT job FROM outbox WHERE kind='supplement'"))
        self.assertEqual([r['job'] for r in replies], [jid])

    def test_status_query_does_not_run_a_model(self):
        self.create_task();before=self.relay.status()['events']
        self.worker.accept(self.change('状态 TASK-100'));self.worker.step()
        self.assertEqual(self.relay.status()['events'],before)
        self.assertIn('TASK-100',self.sent[-1][1]['text'])

    def test_unknown_send_is_not_replayed_after_restart(self):
        self.worker.accept(self.change('帮助'))
        with self.worker.db() as db:
            message = db.execute('SELECT * FROM messages').fetchone()
        self.worker.process(message)
        def timeout(*args):raise TimeoutError()
        self.worker.lark=timeout;self.worker.flush()
        self.assertEqual(self.worker.stats()['outbox'],{'uncertain':1})
        other=TaskIngress(self.config_file,relay=self.relay,lark=lambda *args:self.fail('must not resend'))
        other.flush()

    def test_migrated_workspace_links_and_alt_commands_stay_on_original_job(self):
        self.config.update(issue_prefix='ALT',workspace_slug='personal-alt',app_url='http://localhost:50342')
        self.config_file.write_text(json.dumps(self.config))
        self.relay.native.cli=lambda *args:{'identifier':'ALT-100'}
        self.worker=TaskIngress(self.config_file,relay=self.relay,lark=lambda args,body:
            (self.sent.append((args,body)) or {'message_id':'om_reply','chat_id':'oc_private'}))
        jid=self.create_task()
        self.assertIn('http://localhost:50342/personal-alt/issues/ALT-100',self.sent[-1][1]['text'])
        self.worker.accept(self.change('补充 ALT-100 保持兼容'));self.worker.step()
        self.assertEqual(self.relay.get(jid)['version'],2)
        self.worker.accept(self.change('状态 ALT-100',mid='om_status',eid='status'));self.worker.step()
        self.assertIn('ALT-100',self.sent[-1][1]['text'])
        self.assertEqual(len(self.relay.status()['jobs']),1)


if __name__=='__main__':unittest.main()
