"""Personal decision outbox, consumed by the existing authenticated Feishu connection.

No HTTP listener, extra WebSocket consumer, shell commands, or copied credentials.
"""
import contextlib
import datetime
import html
import json
import re
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request


def card_capable_client(base):
    """Handle CARD frames skipped by lark-oapi's WS client, without editing it.

    Non-card frames keep the SDK implementation. Card frames keep the original
    protobuf envelope, SDK fragment assembly and registered callback dispatcher.
    """
    import base64
    from lark_oapi.core.json import JSON
    from lark_oapi.ws.client import _get_by_key
    from lark_oapi.ws.const import HEADER_TYPE, HEADER_MESSAGE_ID, HEADER_SUM, HEADER_SEQ, HEADER_BIZ_RT
    from lark_oapi.ws.model import Response

    class CardCapableClient(base):
        personal_card_frames = 0

        async def _handle_data_frame(self, frame):
            if _get_by_key(frame.headers, HEADER_TYPE) != 'card':
                return await super()._handle_data_frame(frame)
            self.personal_card_frames += 1
            headers = frame.headers
            payload = frame.payload
            total = int(_get_by_key(headers, HEADER_SUM))
            if total > 1:
                payload = self._combine(_get_by_key(headers, HEADER_MESSAGE_ID), total,
                                        int(_get_by_key(headers, HEADER_SEQ)), payload)
                if payload is None:
                    return
            start = time.monotonic()
            response = Response(code=200)
            try:
                result = self._event_handler.do_without_validation(payload)
                if result is not None:
                    response.data = base64.b64encode(JSON.marshal(result).encode())
            except Exception:
                response = Response(code=500)
            header = headers.add()
            header.key, header.value = HEADER_BIZ_RT, str(int((time.monotonic() - start) * 1000))
            frame.payload = JSON.marshal(response).encode()
            await self._write_message(frame.SerializeToString())

    return CardCapableClient


def plain(value, limit=500):
    value = str(value)[:limit]
    return html.escape(value).replace('@', '&#64;').replace('[', '&#91;').replace(']', '&#93;')


def decision_payload(issue):
    raw = (issue.get('metadata') or {}).get('personal_decision')
    if not isinstance(raw, str) or len(raw.encode()) > 4000:
        raise ValueError('missing_personal_decision_metadata')
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError('invalid_decision')
    for name in ('summary', 'reason', 'resume_agent', 'request_id'):
        if not isinstance(data.get(name), str) or not data[name].strip():
            raise ValueError('missing_' + name)
    if len(data['summary']) > 500 or len(data['reason']) > 500:
        raise ValueError('decision_too_long')
    if not re.fullmatch(r'[A-Za-z0-9._-]{1,80}', data['request_id']):
        raise ValueError('invalid_request_id')
    if data['resume_agent'] not in {'developer', 'ops', 'researcher', 'none'}:
        raise ValueError('invalid_resume_agent')
    if data['resume_agent'] == 'none' and data.get('test') is not True:
        raise ValueError('none_reserved_for_connection_test')
    if 'test' in data and not isinstance(data['test'], bool):
        raise ValueError('invalid_test_flag')
    if data.get('resume_mode') not in {None,'relay'}:
        raise ValueError('invalid_resume_mode')
    if data.get('resume_mode')=='relay':
        if data.get('test') or not re.fullmatch(r'[0-9a-f-]{36}',str(data.get('relay_job',''))):
            raise ValueError('invalid_relay_job')
    return data


def render_card(row, outcome=None):
    issue, request = json.loads(row['issue_json']), json.loads(row['request_json'])
    label = {'approve': '已同意', 'reject': '已拒绝', 'defer': '已暂缓', 'stale': '版本已变化，请重新核对',
             'uncertain': '结果待核对，未自动重试'}.get(outcome, '待你决定')
    buttons = []
    for action, title, style in [('approve', '同意建议', 'primary_filled'),
                                  ('reject', '拒绝', 'default'), ('defer', '暂缓', 'default')]:
        buttons.append({'tag': 'column', 'width': 'weighted', 'weight': 1, 'elements': [{
            'tag': 'button', 'text': {'tag': 'plain_text', 'content': title}, 'type': style,
            'width': 'fill', 'disabled': outcome is not None,
            'behaviors': [{'type': 'callback', 'value': {'personal_decision': row['id'], 'action': action}}]}]})
    return {'schema': '2.0', 'config': {'update_multi': True, 'width_mode': 'default', 'enable_forward': False},
        'header': {'title': {'tag': 'plain_text', 'content': '个人自动化 · ' + label},
            'subtitle': {'tag': 'plain_text', 'content': str(issue.get('identifier', '')) + ' · 个人决策'},
            'icon': {'tag': 'standard_icon', 'token': 'approval_colorful'}, 'template': 'blue'},
        'body': {'direction': 'vertical', 'padding': '12px 12px 20px 12px', 'vertical_spacing': '12px',
            'elements': [
                {'tag': 'column_set', 'flex_mode': 'none', 'columns': [{'tag': 'column',
                    'width': 'weighted', 'weight': 1, 'background_style': 'blue-50', 'padding': '12px',
                    'elements': [{'tag': 'markdown', 'content': '**' + plain(request['summary']) + '**'}]}]},
                {'tag': 'markdown', 'content': plain(request['reason']) + '\n[查看工单和证据](' + row['issue_url'] + ')'},
                {'tag': 'column_set', 'flex_mode': 'none', 'horizontal_spacing': '8px', 'columns': buttons}]}}


class DecisionBridge:
    def __init__(self, config_file, *, api=None, lark=None):
        self.config = json.loads(Path(config_file).read_text())
        self.root = Path(self.config['root'])
        self.rules = json.loads((self.root / 'config/rules.json').read_text())
        self.deployment = json.loads((self.root / 'state/deployment.json').read_text())
        self.db_path = Path(self.config['database'])
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.api = api or self._api
        self.lark = lark or self._lark
        self.last_poll = 0
        self.last_error = None
        self.invalid_metadata = 0
        self.callback_attempts = 0
        self.last_callback_result = None
        with self.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS decisions (
                id TEXT PRIMARY KEY, issue_id TEXT NOT NULL, request_key TEXT NOT NULL,
                issue_json TEXT NOT NULL, request_json TEXT NOT NULL, issue_url TEXT NOT NULL,
                state TEXT NOT NULL, action TEXT, message_id TEXT, chat_id TEXT,
                created REAL NOT NULL, expires REAL NOT NULL, event_id TEXT, error TEXT,
                patched INTEGER NOT NULL DEFAULT 0, UNIQUE(issue_id, request_key))''')
            # Never replay a write whose process died before persisting its receipt.
            db.execute("UPDATE decisions SET state='uncertain', error='process_interrupted_during_write' WHERE state IN ('sending','applying')")

    @contextlib.contextmanager
    def connect(self):
        with contextlib.closing(sqlite3.connect(self.db_path, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def _api(self, method, path, data=None):
        cfg = json.loads((Path.home() / '.multica/profiles' / self.rules['profile'] / 'config.json').read_text())
        origin = urllib.parse.urlsplit(cfg['server_url'])
        if origin.scheme != 'http' or origin.hostname not in {'127.0.0.1', 'localhost', '::1'}:
            raise ValueError('owner_localhost_forward_required')
        req = urllib.request.Request(cfg['server_url'] + path, method=method,
            data=None if data is None else json.dumps(data).encode(), headers={
                'Authorization': 'Bearer ' + cfg['token'], 'X-Workspace-ID': self.rules['workspace_id'],
                'Content-Type': 'application/json'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=20) as r:
            return json.load(r)

    def _lark(self, args, payload):
        p = subprocess.run([self.config['lark_cli'], '--profile', self.config['lark_profile']] + args,
            input=json.dumps(payload, ensure_ascii=False), text=True, capture_output=True,
            timeout=25, cwd=self.root)
        if p.returncode:
            raise RuntimeError('feishu_write_receipt_unknown')
        data = json.loads(p.stdout)
        if data.get('ok') is not True:
            raise RuntimeError('feishu_write_receipt_unknown')
        return data.get('data', {})

    def _set(self, did, **changes):
        with self.connect() as db:
            db.execute('UPDATE decisions SET ' + ','.join(k + '=?' for k in changes) + ' WHERE id=?',
                       [*changes.values(), did])

    def enqueue(self, issue):
        projects = {self.deployment['project_id'], self.deployment['delivery_project_id'],*self.config.get('relay_projects',[])}
        if (issue.get('workspace_id') != self.rules['workspace_id'] or issue.get('project_id') not in projects
                or issue.get('status') != self.deployment['statuses']['decision']
                or issue.get('assignee_type') != 'member' or issue.get('assignee_id') != self.rules['owner_id']):
            raise ValueError('issue_scope_mismatch')
        request = decision_payload(issue)
        if request.get('resume_mode')=='relay':
            self.validate_relay_request(issue,request)
        elif issue['project_id'] in self.config.get('relay_projects',[]):
            raise ValueError('relay_project_requires_controller_resume')
        if (issue['project_id'] == self.deployment['delivery_project_id'] and request['resume_agent'] not in {'developer', 'none'}):
            raise ValueError('delivery_resumes_through_development_gate')
        did = str(uuid.uuid4())
        url = self.config['app_url'].rstrip('/') + '/' + self.rules['workspace_slug'] + '/issues/' + issue['identifier']
        with self.connect() as db:
            existing = db.execute('SELECT id FROM decisions WHERE issue_id=? AND request_key=?',
                                  (issue['id'], request['request_id'])).fetchone()
            if existing:
                return existing['id']
            active = db.execute("SELECT * FROM decisions WHERE issue_id=? AND state IN ('sending','pending','accepted','applying','uncertain')", (issue['id'],)).fetchone()
            if active:
                if active['state']=='pending' and active['request_key']!=request['request_id']:
                    db.execute("UPDATE decisions SET state='stale',error='proposal_replaced' WHERE id=?",(active['id'],))
                else:
                    return active['id']
            db.execute('INSERT INTO decisions (id,issue_id,request_key,issue_json,request_json,issue_url,state,created,expires) VALUES (?,?,?,?,?,?,?,?,?)',
                (did, issue['id'], request['request_id'], json.dumps(issue), json.dumps(request), url, 'sending', time.time(), time.time() + 86400))
        with self.connect() as db:
            row = db.execute('SELECT * FROM decisions WHERE id=?', (did,)).fetchone()
        try:
            receipt = self.lark(['im', '+messages-send', '--as', 'bot', '--user-id', self.config['owner_open_id'],
                '--idempotency-key', did, '--msg-type', 'interactive', '--content', '-', '--format', 'json'], render_card(row))
            mid, chat = receipt.get('message_id'), receipt.get('chat_id')
            if not isinstance(mid, str) or not mid.startswith('om_') or not isinstance(chat, str) or not chat.startswith('oc_'):
                raise RuntimeError('missing_feishu_message_receipt')
            self._set(did, state='pending', message_id=mid, chat_id=chat)
        except Exception:
            self._set(did, state='uncertain', error='send_receipt_unknown')
            raise
        return did

    def validate_relay_request(self,issue,request):
        """The card can only resume a live controller-owned job on this exact issue."""
        if issue['project_id'] not in self.config.get('relay_projects',[]) or not self.config.get('relay_config'):
            raise ValueError('relay_project_not_allowed')
        cfg=json.loads(Path(self.config['relay_config']).read_text())
        uri = Path(cfg['database']).resolve().as_uri() + '?mode=ro'
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
            db.row_factory=sqlite3.Row
            job=db.execute('SELECT * FROM jobs WHERE id=?',(request['relay_job'],)).fetchone()
        if not job or job['issue']!=issue['id'] or job['state'] not in {'owner_preparing','owner_wait'}:
            raise ValueError('relay_job_not_waiting_on_original_issue')
        data=json.loads(job['data'])
        if data.get('owner_request')!=request or data.get('owner_version')!=job['version']:
            raise ValueError('relay_proposal_scope_changed')

    def accept(self, raw):
        """Only validate and commit inside the 3-second callback deadline; no network."""
        self.callback_attempts += 1
        header, event = raw.get('header') or {}, raw.get('event') or {}
        operator, context = event.get('operator') or {}, event.get('context') or {}
        value = (event.get('action') or {}).get('value') or {}
        if not isinstance(value, dict):
            return 'forbidden'
        did, action = value.get('personal_decision'), value.get('action')
        if (operator.get('open_id') != self.config['owner_open_id']
                or operator.get('tenant_key') != self.config['tenant_id']
                or header.get('event_type') != 'card.action.trigger'
                or (header.get('app_id') and header['app_id'] != self.config['app_id'])
                or event.get('host') != 'im_message' or not header.get('event_id')
                or action not in {'approve', 'reject', 'defer'} or not isinstance(did, str)):
            return 'forbidden'
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM decisions WHERE id=?', (did,)).fetchone()
            if not row or context.get('open_message_id') != row['message_id'] or context.get('open_chat_id') != row['chat_id']:
                return 'forbidden'
            if row['state'] != 'pending':
                return 'duplicate'
            if time.time() > row['expires']:
                db.execute("UPDATE decisions SET state='stale' WHERE id=?", (did,))
                return 'expired'
            db.execute("UPDATE decisions SET state='accepted', action=?, event_id=? WHERE id=?",
                       (action, header['event_id'], did))
        return 'accepted'

    def apply(self, row):
        request, snapshot = json.loads(row['request_json']), json.loads(row['issue_json'])
        issue = self.api('GET', '/api/issues/' + row['issue_id'])
        if (issue.get('revision') != snapshot.get('revision') or issue.get('status') != self.deployment['statuses']['decision']
                or issue.get('assignee_id') != self.rules['owner_id'] or issue.get('metadata') != snapshot.get('metadata')):
            self._set(row['id'], state='stale', error='issue_changed_since_card')
            return
        if request.get('resume_mode')=='relay':
            try:
                self.validate_relay_request(issue,request)
            except ValueError:
                self._set(row['id'],state='stale',error='relay_scope_changed')
                return
        if row['action'] == 'defer':
            self._set(row['id'], state='applied')
            return
        now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat(timespec='seconds')
        choice = '同意' if row['action'] == 'approve' else '拒绝'
        original = issue.get('description') or ''
        body = {'expected_revision': snapshot['revision'], 'description_base': original,
                'description': original + '\n\n## 本人决定\n' + now + ' 负责人在飞书点击「' + choice + '」。\n范围：' + request['summary'] + '\n依据：' + request['reason'],
                'status': 'cancelled' if row['action'] == 'reject' else 'todo'}
        if row['action'] == 'approve':
            if request.get('resume_mode')=='relay':
                # Only the relay may schedule the next native run, after observing
                # the durable real callback and exact proposal/version binding.
                body.update(status='in_progress',suppress_run=True)
            elif request.get('test') is True:
                body.update(status='done', suppress_run=True)
            else:
                body.update(assignee_type='agent', assignee_id=self.deployment['agents'][request['resume_agent']])
        elif request.get('resume_mode')=='relay':
            body['suppress_run']=True
        self._set(row['id'], state='applying')
        try:
            self.api('PUT', '/api/issues/' + row['issue_id'], body)
            self._set(row['id'], state='applied')
        except urllib.error.HTTPError as error:
            self._set(row['id'], state='stale' if error.code == 409 else 'uncertain', error='issue_write_http_' + str(error.code))
        except Exception:
            self._set(row['id'], state='uncertain', error='issue_write_receipt_unknown')

    def step(self):
        with self.connect() as db:
            row = db.execute("SELECT * FROM decisions WHERE state='accepted' ORDER BY created LIMIT 1").fetchone()
        if row:
            self.apply(row)
        with self.connect() as db:
            rows = db.execute("SELECT * FROM decisions WHERE patched=0 AND state IN ('applied','stale','uncertain') AND message_id IS NOT NULL LIMIT 5").fetchall()
        for row in rows:
            outcome = row['action'] if row['state'] == 'applied' else row['state']
            self.lark(['im', 'messages', 'patch', '--as', 'bot', '--message-id', row['message_id'], '--data', '-'],
                      {'content': json.dumps(render_card(row, outcome), ensure_ascii=False)})
            self._set(row['id'], patched=1)
        if time.time() - self.last_poll < 10:
            return
        self.last_poll = time.time()
        for project in dict.fromkeys([self.deployment['project_id'], self.deployment['delivery_project_id'],*self.config.get('relay_projects',[])]):
            query = urllib.parse.urlencode({'project_id': project, 'status': self.deployment['statuses']['decision'], 'limit': 50})
            result = self.api('GET', '/api/issues?' + query)
            issues = result.get('issues', []) if isinstance(result, dict) else result
            for issue in issues:
                try:
                    self.enqueue(issue)
                except (ValueError, KeyError, TypeError):
                    self.invalid_metadata += 1

    def run(self, stopped):
        while not stopped.is_set():
            try:
                self.step()
                self.last_error = None
            except Exception as error:
                # Exception messages can contain transport URLs or response data.
                self.last_error = type(error).__name__
            stopped.wait(1)

    def stats(self):
        with self.connect() as db:
            counts = dict(db.execute('SELECT state,count(*) FROM decisions GROUP BY state').fetchall())
        return {'enabled': True, 'states': counts, 'last_error': self.last_error,
                'invalid_metadata': self.invalid_metadata, 'callback_attempts': self.callback_attempts,
                'last_callback_result': self.last_callback_result,
                'callback_received': sum(counts.get(k, 0) for k in ['accepted', 'applying', 'applied'])}
