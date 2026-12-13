"""Authenticated owner DM inbox and bounded response outbox on the existing WS.

The SDK callback only persists. It never starts models or calls another service.
"""
import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid


def canonical(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'))


class TaskIngress:
    def __init__(self,config_file,*,relay=None,lark=None):
        self.config=json.loads(Path(config_file).read_text())
        self.issue_prefix=self.config.get('issue_prefix','TASK')
        self.workspace_slug=self.config.get('workspace_slug','personal-workspace')
        if not re.fullmatch(r'[A-Z][A-Z0-9]{0,15}',self.issue_prefix):
            raise ValueError('invalid_issue_prefix')
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,79}',self.workspace_slug):
            raise ValueError('invalid_workspace_slug')
        self.issue_pattern=re.escape(self.issue_prefix)+r'-\d+'
        self.path=Path(self.config['database'])
        self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        if relay is None:
            spec=importlib.util.spec_from_file_location('personal_task_relay',Path(__file__).with_name('relay.py'))
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
            relay=module.Relay(json.loads(Path(self.config['relay_config']).read_text()))
        self.relay,self.lark=relay,lark
        self.last_error=None
        with self.db() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS messages(mid TEXT PRIMARY KEY,event TEXT,chat TEXT,digest TEXT,
              text TEXT,state TEXT,job TEXT,received REAL,error TEXT);
            CREATE TABLE IF NOT EXISTS deliveries(event TEXT PRIMARY KEY,mid TEXT);
            CREATE TABLE IF NOT EXISTS tasks(job TEXT PRIMARY KEY,root TEXT,identifier TEXT UNIQUE,completed INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY,kind TEXT,mid TEXT,job TEXT,chat TEXT,
              text TEXT,state TEXT,message_id TEXT,error TEXT,created REAL);
            UPDATE outbox SET state='uncertain',error='process_interrupted_during_send' WHERE state='sending';
            ''')
        os.chmod(self.path,0o600)

    @contextlib.contextmanager
    def db(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def accept(self,envelope):
        header,event=envelope.get('header') or {},envelope.get('event') or {}
        sender,message=event.get('sender') or {},event.get('message') or {}
        if (header.get('event_type')!='im.message.receive_v1' or message.get('chat_type')!='p2p' or
            sender.get('sender_type')!='user' or (sender.get('sender_id') or {}).get('open_id')!=self.config['owner_open_id']):
            return False
        if (header.get('tenant_key')!=self.config['tenant_id'] or sender.get('tenant_key')!=self.config['tenant_id'] or
            header.get('app_id')!=self.config['app_id']):
            raise ValueError('personal_message_identity_mismatch')
        mid,chat,eid=message.get('message_id'),message.get('chat_id'),header.get('event_id')
        if not all(isinstance(x,str) and 0<len(x)<=200 for x in (mid,chat,eid)) or not mid.startswith('om_') or not chat.startswith('oc_'):
            raise ValueError('personal_message_identifiers_invalid')
        raw=json.loads(message.get('content','{}'))
        text=raw.get('text') if message.get('message_type')=='text' and isinstance(raw,dict) else '帮助'
        if not isinstance(text,str) or len(text)>8000:
            raise ValueError('personal_text_invalid')
        fingerprint=hashlib.sha256(canonical({'chat':chat,'content':message.get('content'),
            'type':message.get('message_type'),'owner':self.config['owner_open_id']}).encode()).hexdigest()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            oldevent=db.execute('SELECT mid FROM deliveries WHERE event=?',(eid,)).fetchone()
            old=db.execute('SELECT * FROM messages WHERE mid=?',(mid,)).fetchone()
            if oldevent and oldevent['mid']!=mid:raise ValueError('personal_event_rebinding')
            if old and old['digest']!=fingerprint:raise ValueError('personal_message_rebinding')
            if not old:
                pending=db.execute("SELECT count(*) FROM messages WHERE state='pending'").fetchone()[0]
                if pending>=100:raise ValueError('personal_inbox_full')
                db.execute('INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?)',
                           (mid,eid,chat,fingerprint,text.strip(),'pending',None,time.time(),None))
            db.execute('INSERT OR IGNORE INTO deliveries VALUES(?,?)',(eid,mid))
        return True

    def outgoing(self,kind,mid,job,chat,text):
        key=str(uuid.uuid5(uuid.NAMESPACE_URL,kind+':'+mid+':'+str(job)))
        with self.db() as db:
            db.execute('INSERT OR IGNORE INTO outbox(id,kind,mid,job,chat,text,state,created) VALUES(?,?,?,?,?,?,?,?)',
                       (key,kind,mid,job,chat,text,'pending',time.time()))

    def task(self,identifier):
        with self.db() as db:
            row=db.execute('SELECT * FROM tasks WHERE identifier=?',(identifier.upper(),)).fetchone()
            return self.relay.get(row['job']) if row else None

    def process(self,row):
        text=row['text'];job=None
        new=re.fullmatch(r'(?:派任务|/task)\s*[:：]?\s*(.+)',text,re.S)
        extra=re.fullmatch(r'补充\s+('+self.issue_pattern+r')\s*[:：]?\s+(.+)',text,re.S|re.I)
        status=re.fullmatch(r'状态(?:\s+('+self.issue_pattern+r'))?',text,re.I)
        if new:
            summary=new[1].strip()
            if not summary or len(summary)>1900:raise ValueError('task_must_be_1_to_1900_characters')
            event={'source':self.config['source'],'type':'task.new','object':row['mid'],
                'summary':summary,'idempotency_key':self.config['app_id']+':'+row['mid'],
                'origin':{'message_id':row['mid'],'chat_id':row['chat'],'event_id':row['event']}}
            result=self.relay.ingest(event);job=result['job']
            if not job:raise ValueError('personal_route_not_enabled')
            with self.db() as db:db.execute('INSERT OR IGNORE INTO tasks(job,root) VALUES(?,?)',(job,row['mid']))
        elif extra:
            original=self.task(extra[1])
            if not original or original['state'] in {'done','nothing','cancelled'}:
                raise ValueError('original_active_task_not_found')
            result=self.relay.ingest({'source':self.config['source'],'type':'task.followup',
                'object':original['lane'],'summary':extra[2].strip(),
                'idempotency_key':self.config['app_id']+':'+row['mid'],
                'origin':{'message_id':row['mid'],'chat_id':row['chat'],'event_id':row['event']}})
            if result['job']!=original['id']:raise ValueError('supplement_must_keep_original_job')
            job=original['id']
            self.outgoing('supplement',row['mid'],job,row['chat'],'已把补充并入 '+extra[1].upper()+'，不会另开任务。')
        elif status:
            with self.db() as db:
                rows=db.execute('SELECT * FROM tasks ORDER BY rowid DESC LIMIT 5').fetchall()
            lines=[]
            for task in rows:
                if status[1] and task['identifier']!=status[1].upper():continue
                item=self.relay.get(task['job'])
                labels={'owner_wait':'等你决定','owner_preparing':'准备决策卡','running':'执行中','done':'已完成',
                        'queued':'排队中','ci':'检查与交付中','uncertain':'回执待核对','blocked':'需要处理','receipt_repair':'回执待解析'}
                lines.append((task['identifier'] or task['job'][:8])+'：'+labels.get(item['state'],item['state']))
            self.outgoing('status',row['mid'],None,row['chat'],'\n'.join(lines) or '暂未找到你从飞书派发的任务。')
        else:
            self.outgoing('help',row['mid'],None,row['chat'],
                '个人自动化已接通。\n派任务 <任务内容>\n补充 '+self.issue_prefix+'-编号 <补充内容>\n状态 ['+self.issue_prefix+'-编号]\n'
                '默认在已绑定的个人验收仓库处理；需要你决定时会发卡片，同意后继续原工单。')
        with self.db() as db:db.execute("UPDATE messages SET state='processed',job=? WHERE mid=?",(job,row['mid']))

    def sync_tasks(self):
        with self.db() as db:tasks=[dict(x) for x in db.execute('SELECT * FROM tasks WHERE completed=0')]
        for task in tasks:
            job=self.relay.get(task['job'])
            if not job or not job['issue']:continue
            with self.db() as db:message=db.execute('SELECT * FROM messages WHERE mid=?',(task['root'],)).fetchone()
            if not task['identifier']:
                issue=self.relay.native.cli('issue','get',job['issue']);identifier=issue['identifier']
                with self.db() as db:db.execute('UPDATE tasks SET identifier=? WHERE job=?',(identifier,job['id']))
                self.outgoing('ack',task['root'],job['id'],message['chat'],
                    '已接单 '+identifier+'。\n'+self.config['app_url'].rstrip('/')+'/'+self.workspace_slug+'/issues/'+identifier+
                    '\n需要决定时会发卡片；可发“状态 '+identifier+'”查询。')
            if job['state'] in {'done','nothing','cancelled'}:
                data=json.loads(job['data']);identifier=task['identifier'] or identifier
                result=identifier+'：'+('已完成' if job['state']=='done' else '已结束')+'。\n'+data.get('conclusion','')
                if data.get('pr_url'):result+='\n'+data['pr_url']
                self.outgoing('result',task['root'],job['id'],message['chat'],result[:3500])
                with self.db() as db:db.execute('UPDATE tasks SET completed=1 WHERE job=?',(job['id'],))

    def flush(self):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute("SELECT * FROM outbox WHERE state='pending' ORDER BY created LIMIT 1").fetchone()
            if not row:return
            db.execute("UPDATE outbox SET state='sending' WHERE id=?",(row['id'],))
        try:
            result=self.lark(['im','+messages-send','--as','bot','--user-id',self.config['owner_open_id'],
                '--idempotency-key',row['id'],'--msg-type','text','--content','-','--format','json'],{'text':row['text']})
            if not str(result.get('message_id','')).startswith('om_') or result.get('chat_id')!=row['chat']:
                raise ValueError('personal_reply_receipt_mismatch')
            with self.db() as db:db.execute("UPDATE outbox SET state='sent',message_id=? WHERE id=?",(result['message_id'],row['id']))
        except Exception:
            with self.db() as db:db.execute("UPDATE outbox SET state='uncertain',error='send_receipt_unknown' WHERE id=?",(row['id'],))

    def step(self):
        with self.db() as db:row=db.execute("SELECT * FROM messages WHERE state='pending' ORDER BY received LIMIT 1").fetchone()
        if row:
            try:self.process(row)
            except ValueError as error:
                self.outgoing('invalid',row['mid'],None,row['chat'],'这条派单未执行：'+str(error)+
                              '\n请使用“派任务 <任务内容>”或“补充 '+self.issue_prefix+'-编号 <补充内容>”。')
                with self.db() as db:db.execute("UPDATE messages SET state='rejected',error=? WHERE mid=?",(str(error),row['mid']))
        self.sync_tasks();self.flush()

    def run(self,stopped):
        while not stopped.is_set():
            try:self.step();self.last_error=None
            except Exception as error:self.last_error=type(error).__name__
            stopped.wait(2)

    def stats(self):
        with self.db() as db:
            messages=dict(db.execute('SELECT state,count(*) FROM messages GROUP BY state').fetchall())
            outbox=dict(db.execute('SELECT state,count(*) FROM outbox GROUP BY state').fetchall())
        return {'enabled':True,'messages':messages,'outbox':outbox,'last_error':self.last_error}
