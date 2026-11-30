#!/usr/bin/env python3
"""Configure personal Multica objects; never dispatch an agent as a setup test."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import urllib.request

ROOT = Path(__file__).resolve().parent
RULES = json.loads((ROOT / 'config/rules.json').read_text())
STATE = ROOT / 'state/deployment.json'
CLI = [os.environ.get('MULTICA_CLI_PATH', 'multica'), '--profile', RULES['profile'], '--workspace-id', RULES['workspace_id']]
ROLES = {
    'developer': ('开发执行', '实现明确授权的个人项目改动，提交可审阅结果。', False),
    'reviewer': ('代码审查', '只读审查真实缺陷，最多三轮。', True),
    'verifier': ('交付核验', '核对交付版本、测试证据与实际完成状态。', False),
    'researcher': ('资料研究', '核对来源，整理个人经验和决定。', True),
    'ops': ('只读巡检', '只读检查个人服务与任务，不执行运维恢复。', True),
}


def atomic_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    with tmp.open('w') as f:
        os.chmod(tmp, 0o600)
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def cli(*args):
    p = subprocess.run(CLI + list(args) + ['--output', 'json'],
                       capture_output=True, text=True, timeout=45, cwd=ROOT)
    if p.returncode:
        raise RuntimeError(p.stderr[:1500])
    return json.loads(p.stdout)


def api(method, path, data=None):
    cfg = json.loads((Path.home() / '.multica/profiles' / RULES['profile'] / 'config.json').read_text())
    req = urllib.request.Request(cfg['server_url'] + path, method=method,
        data=None if data is None else json.dumps(data).encode(), headers={
            'Authorization': 'Bearer ' + cfg['token'],
            'X-Workspace-ID': RULES['workspace_id'], 'Content-Type': 'application/json'})
    # Personal localhost forward: credentials never enter proxy logs.
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as r:
        return json.load(r)


def setup():
    state = json.loads(STATE.read_text()) if STATE.exists() else {'agents': {}, 'autopilots': {}}
    if state.get('pending'):
        raise RuntimeError('An earlier write has no confirmed receipt. Reconcile state/pending before retrying.')

    def write(label, fn):
        state['pending'] = label
        atomic_json(STATE, state)
        result = fn()
        state.pop('pending')
        return result

    runtimes = cli('runtime', 'list')
    runtime = next(x for x in runtimes if x['id'] == RULES['runtime_id'])
    assert runtime['owner_id'] == RULES['owner_id'] and runtime['status'] == 'online'
    members = cli('workspace', 'member', 'list')
    assert len(members) == 1 and members[0]['user_id'] == RULES['owner_id'], 'Personal workspace must have only its owner'

    common = (ROOT / 'instructions/common.md').read_text()
    available_agents = cli('agent', 'list')
    for role, (name, description, readonly) in ROLES.items():
        if role in state['agents']:
            continue
        assert not any(a['name'] == name for a in available_agents), 'Unexpected pre-existing agent; inspect before adopting'
        instructions = common + '\n\n' + (ROOT / f'instructions/{role}.md').read_text()
        instructions += '\n\n个人决策入口按本项目个人决策协议写工单 metadata，再进入待本人决策列。只通知本人，不能指定其他收件人。'
        args = ['agent', 'create', '--name', name, '--description', description,
                '--runtime-id', RULES['runtime_id'], '--permission-mode', 'private',
                '--max-concurrent-tasks', '1', '--instructions', instructions]
        if readonly:
            args += ['--custom-args', json.dumps(['-c', 'default_permissions="personal-read"',
                '-c', 'permissions.personal-read.extends=":read-only"',
                '-c', 'permissions.personal-read.network.enabled=true', '-c', 'approval_policy="never"'])]
        else:
            args += ['--custom-args', json.dumps(['-c', 'default_permissions="personal-edit"',
                '-c', 'permissions.personal-edit.extends=":workspace"',
                '-c', 'permissions.personal-edit.network.enabled=true',
                '-c', 'approval_policy="never"'])]
        agent = write('create_agent:' + role, lambda: cli(*args))
        state['agents'][role] = agent['id']
        atomic_json(STATE, state)
        print('Configured agent:', role, agent['id'], flush=True)

    if not state.get('project_id'):
        description = common + '\n\n这是个人自动化的控制项目，不默认绑定任何产品代码仓库。开发事件必须指定本人项目目录或已绑定资源；不从标题猜测目标。常规结果只留工单，决策调用本人专用决策入口。'
        p = write('create_project', lambda: cli('project', 'create', '--title', RULES['project_title'],
            '--description', description, '--lead', RULES['owner_id'], '--status', 'in_progress', '--icon', '⚙️'))
        state['project_id'] = p['id']
        atomic_json(STATE, state)
    if not state.get('workflow_id'):
        steps = [{'status_key': 'backlog'}, {'status_key': 'todo'}, {'status_key': 'in_progress'},
                 *[{'new_status': {'name': name, 'category': 'started'}}
                   for name in ['代码审查', '交付核验', '待本人决策']],
                 {'status_key': 'blocked'}, {'status_key': 'done'}, {'status_key': 'cancelled'}]
        steps_file = ROOT / 'state/steps-initial.json'
        atomic_json(steps_file, steps)
        wf = write('create_workflow', lambda: cli('workflow', 'create', '--name', RULES['workflow_name'],
            '--description', '个人事件进入对应助手；代码经过独立审查与核验，确需本人决定才停在决策列。',
            '--steps-file', str(steps_file)))
        state['workflow_id'] = wf['id']
        atomic_json(STATE, state)
    if not state.get('workflow_bound'):
        statuses = api('GET', '/api/issue-statuses')
        if isinstance(statuses, dict):
            statuses = statuses.get('statuses', statuses.get('issue_statuses', []))
        keys = {s['name']: s['key'] for s in statuses}
        review, verify, decision = (keys[n] for n in ['代码审查', '交付核验', '待本人决策'])
        state['statuses'] = {'review': review, 'verify': verify, 'decision': decision}
        steps = [
            {'status_key': 'backlog'}, {'status_key': 'todo'}, {'status_key': 'in_progress'},
            {'status_key': decision, 'handler': {'type': 'member', 'id': RULES['owner_id']},
             'instructions': '等待本人决定，不自动批准，不定时催问。'},
            {'status_key': 'blocked', 'handler': {'type': 'member', 'id': RULES['owner_id']}},
            {'status_key': 'done'}, {'status_key': 'cancelled'}]
        atomic_json(ROOT / 'state/steps.json', steps)
        write('update_workflow', lambda: cli('workflow', 'update', state['workflow_id'], '--steps-file', str(ROOT / 'state/steps.json')))
        atomic_json(STATE, state)
        write('bind_workflow', lambda: api('POST', '/api/projects/' + state['project_id'] + '/workflow', {'workflow_id': state['workflow_id']}))
        state['workflow_bound'] = True
        atomic_json(STATE, state)

    if not state.get('delivery_project_id'):
        p = write('create_delivery_project', lambda: cli('project', 'create', '--title', '开发交付',
            '--description', common + '\n\n开发任务必须明确目标仓库及验收条件；准备、独立审查、核验逐步交接。尚未绑定产品仓库与独立 CI，不能宣称自动发布。',
            '--lead', RULES['owner_id'], '--status', 'in_progress'))
        state['delivery_project_id'] = p['id']
        atomic_json(STATE, state)
    if not state.get('delivery_workflow_id'):
        review, verify, decision = (state['statuses'][n] for n in ['review', 'verify', 'decision'])
        steps = [
            {'status_key': 'backlog'},
            {'status_key': 'todo', 'handler': {'type': 'agent', 'id': state['agents']['developer']},
             'instructions': '完成开发与适当测试后进入代码审查，不自行跳到 done。若需本人授权，先写个人决策元数据，再进入待本人决策。', 'next_status_key': review},
            {'status_key': 'in_progress'},
            {'status_key': review, 'handler': {'type': 'agent', 'id': state['agents']['reviewer']},
             'instructions': '只读独立审查。通过交接核验；有实质缺陷退回 todo，自动交开发执行。最多三轮，之后进入待本人决策。',
             'next_status_key': verify, 'back_status_key': 'todo'},
            {'status_key': verify, 'handler': {'type': 'agent', 'id': state['agents']['verifier']},
             'instructions': '核对交付版本与验收，正常完成 done；需新增授权写个人决策元数据后进入待本人决策；失败退回 todo。',
             'next_status_key': 'done', 'back_status_key': 'todo'},
            {'status_key': decision, 'handler': {'type': 'member', 'id': RULES['owner_id']}},
            {'status_key': 'blocked', 'handler': {'type': 'member', 'id': RULES['owner_id']}},
            {'status_key': 'done'}, {'status_key': 'cancelled'}]
        atomic_json(ROOT / 'state/delivery-steps.json', steps)
        wf = write('create_delivery_workflow', lambda: cli('workflow', 'create', '--name', '开发交付流水线',
            '--steps-file', str(ROOT / 'state/delivery-steps.json')))
        state['delivery_workflow_id'] = wf['id']
        atomic_json(STATE, state)
    if not state.get('delivery_workflow_bound'):
        write('bind_delivery_workflow', lambda: api('POST', '/api/projects/' + state['delivery_project_id'] + '/workflow', {'workflow_id': state['delivery_workflow_id']}))
        state['delivery_workflow_bound'] = True
        atomic_json(STATE, state)

    for rule in RULES['rules']:
        name = rule['name']
        if name in state['autopilots']:
            continue
        prompt = ('仅处理当前工作区个人授权事项。' + common + '\n\n事件规则：' + json.dumps(rule, ensure_ascii=False) +
            '\n每个来源须带稳定 idempotency_key 或 delivery id；相同对象的补充优先跟进原工单。' +
            '\n每日巡检只读检查本人服务、Multica 与已启动队列；每周复盘只读本项目近一周已完成工单和本人决定。' +
            '\n常规结果仅写 Multica；需要本人决策时按个人决策协议写 metadata 并进入待本人决策列。不发群消息，不自动操作 GPU。')
        ap = write('create_autopilot:' + name, lambda: cli('autopilot', 'create', '--title', rule['autopilot'],
            '--description', prompt, '--agent', state['agents'][rule['agent']], '--mode', 'create_issue',
            '--project', state['delivery_project_id'] if rule['agent'] == 'developer' else state['project_id'], '--issue-title-template', rule['autopilot'] + ' {{date}}'))
        state['autopilots'][name] = {'id': ap['id'], 'configured': False}
        atomic_json(STATE, state)
        # Pause before adding any trigger; activation is a separate, recorded step.
        write('pause_autopilot:' + name, lambda: cli('autopilot', 'update', ap['id'], '--status', 'paused'))
        atomic_json(STATE, state)
        args = ['autopilot', 'trigger-add', ap['id'], '--kind', rule['trigger'], '--label', name]
        if rule['trigger'] == 'schedule':
            args += ['--cron', rule['cron'], '--timezone', RULES['timezone']]
        trig = write('add_trigger:' + name, lambda: cli(*args))
        # Webhook credentials are never printed, retained or copied into the repo.
        state['autopilots'][name]['trigger_id'] = trig.get('id')
        state['autopilots'][name]['configured'] = True
        atomic_json(STATE, state)
        print('Configured autopilot:', name, ap['id'], flush=True)
    print('Configuration saved. No agent task was started.')


def verify():
    state = json.loads(STATE.read_text())
    assert not state.get('pending'), 'Unconfirmed configuration write'
    project = cli('project', 'get', state['project_id'])
    assert project['workflow_id'] == state['workflow_id']
    agents = cli('agent', 'list')
    for role, aid in state['agents'].items():
        a = next(x for x in agents if x['id'] == aid)
        assert a['owner_id'] == RULES['owner_id'] and a['permission_mode'] == 'private'
        assert a['runtime_id'] == RULES['runtime_id'] and a['max_concurrent_tasks'] == 1
    wf = cli('workflow', 'get', state['workflow_id'])
    decisions = next(s for s in wf['steps'] if s['status_key'] == state['statuses']['decision'])
    assert decisions['handler'] == {'type': 'member', 'id': RULES['owner_id']}
    autopilots = []
    for name, item in state['autopilots'].items():
        a = cli('autopilot', 'get', item['id'])
        autopilots.append({'name': name, 'id': item['id'], 'status': a.get('autopilot', a).get('status'),
                          'triggers': [{k:t.get(k) for k in ['id', 'kind', 'cron_expression', 'timezone', 'enabled', 'next_run_at']} for t in a.get('triggers', [])]})
    members = cli('workspace', 'member', 'list')
    assert len(members) == 1 and members[0]['user_id'] == RULES['owner_id']
    report = {'workspace_id': RULES['workspace_id'], 'members': 1, 'private_agents': len(state['agents']),
              'project_id': project['id'], 'workflow_id': wf['id'], 'autopilots': autopilots,
              'live_agent_execution_tested': False}
    atomic_json(ROOT / 'evidence/configuration.json', report)
    print(json.dumps(report, ensure_ascii=False, indent=2))


def refresh():
    """Update only the recorded personal objects, never the shared pilot."""
    state = json.loads(STATE.read_text())
    assert not state.get('pending')
    common = (ROOT / 'instructions/common.md').read_text()
    protocol = (ROOT / 'instructions/decision-protocol.md').read_text().replace('{decision_status}', state['statuses']['decision'])
    compatibility_file = ROOT / 'instructions/upstream-compat.md'
    if compatibility_file.exists():
        protocol += '\n\n' + compatibility_file.read_text()
    for role, (name, description, readonly) in ROLES.items():
        current = cli('agent', 'get', state['agents'][role])
        assert current['owner_id'] == RULES['owner_id'] and current['permission_mode'] == 'private'
        instructions = common + '\n\n' + (ROOT / f'instructions/{role}.md').read_text() + '\n\n' + protocol
        custom_args = (['-c', 'default_permissions="personal-read"', '-c', 'permissions.personal-read.extends=":read-only"',
                        '-c', 'permissions.personal-read.network.enabled=true', '-c', 'approval_policy="never"'] if readonly
                       else ['-c', 'default_permissions="personal-edit"',
                             '-c', 'permissions.personal-edit.extends=":workspace"',
                             '-c', 'permissions.personal-edit.network.enabled=true', '-c', 'approval_policy="never"'])
        cli('agent', 'update', current['id'], '--instructions', instructions, '--custom-args', json.dumps(custom_args))
    decision = state['statuses']['decision']
    control_steps = [{'status_key': 'backlog'}, {'status_key': 'todo'}, {'status_key': 'in_progress'},
        {'status_key': decision, 'handler': {'type': 'member', 'id': RULES['owner_id']}},
        {'status_key': 'blocked', 'handler': {'type': 'member', 'id': RULES['owner_id']}},
        {'status_key': 'done'}, {'status_key': 'cancelled'}]
    atomic_json(ROOT / 'state/control-steps.json', control_steps)
    cli('workflow', 'update', state['workflow_id'], '--steps-file', str(ROOT / 'state/control-steps.json'))
    for project in [state['project_id'], state['delivery_project_id']]:
        cli('project', 'update', project, '--description', common + '\n\n' + protocol +
            '\n\n未默认绑定产品仓库或独立 CI；开发事件必须说明真实目标和验收条件。')
    for rule in RULES['rules']:
        pid = state['delivery_project_id'] if rule['agent'] == 'developer' else state['project_id']
        cli('autopilot', 'update', state['autopilots'][rule['name']]['id'], '--project', pid,
            '--description', common + '\n\n' + (ROOT / f'instructions/{rule["agent"]}.md').read_text() +
            '\n\n' + protocol + '\n\n事件规则：' + json.dumps(rule, ensure_ascii=False))
    print('Refreshed recorded personal objects only.')


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['setup', 'refresh', 'verify', 'activate-schedules'])
    args = parser.parse_args()
    if args.command == 'setup':
        setup()
    elif args.command == 'verify':
        verify()
    elif args.command == 'refresh':
        refresh()
    else:
        state = json.loads(STATE.read_text())
        assert not state.get('pending')
        for rule in RULES['rules']:
            if rule['trigger'] == 'schedule':
                result = cli('autopilot', 'update', state['autopilots'][rule['name']]['id'], '--status', 'active')
                print(rule['name'], result.get('autopilot', result)['status'])
