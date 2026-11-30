#!/usr/bin/env python3
"""Import commit-pinned upstream skills into this personal Multica workspace."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess

from manage import ROOT, STATE, RULES, atomic_json

BIN = os.environ.get('MULTICA_CLI_PATH', 'multica')
BASE = [BIN, '--profile', RULES['profile'], '--workspace-id', RULES['workspace_id']]
LOCK = ROOT / 'config/source-skills.lock.json'
RECEIPTS = ROOT / 'state/source-skill-imports.json'
SOURCES = [
    ('agent-autoloop', 'd3a44cac4460f4e0417c3d407baa853de7aa25ff', 'skills/agent-autoloop', []),
    ('agent-autoloop', 'd3a44cac4460f4e0417c3d407baa853de7aa25ff', 'examples/recipes/feedback', ['developer']),
    ('agent-autoloop', 'd3a44cac4460f4e0417c3d407baa853de7aa25ff', 'examples/recipes/ops-alerts', ['ops']),
    ('agent-autoloop', 'd3a44cac4460f4e0417c3d407baa853de7aa25ff', 'examples/recipes/website-watch', ['ops']),
    ('agent-autoloop', 'd3a44cac4460f4e0417c3d407baa853de7aa25ff', 'examples/recipes/github-issues', ['developer']),
    ('agent-autoloop', 'd3a44cac4460f4e0417c3d407baa853de7aa25ff', 'examples/recipes/morning-brief', []),
    ('agent-autoloop', 'd3a44cac4460f4e0417c3d407baa853de7aa25ff', 'examples/recipes/feishu-brief', []),
    ('agent-autoloop', 'd3a44cac4460f4e0417c3d407baa853de7aa25ff', 'examples/recipes/inbox-triage', []),
    ('agent-autoloop', 'd3a44cac4460f4e0417c3d407baa853de7aa25ff', 'examples/recipes/browser-handoff', []),
    ('agent-autoloop', 'd3a44cac4460f4e0417c3d407baa853de7aa25ff', 'examples/skills/weekly-sweep', ['developer']),
    ('khazix-skills', '71cd50ffe1f1f4d400b54be967dc6b59379aff8f', 'leader', ['researcher']),
    ('khazix-skills', '71cd50ffe1f1f4d400b54be967dc6b59379aff8f', 'neat-freak', ['developer', 'verifier']),
]


def call(*args):
    p = subprocess.run(BASE + list(args) + ['--output', 'json'], cwd=ROOT,
                       capture_output=True, text=True, timeout=90)
    if p.returncode:
        raise RuntimeError(p.stderr[:1500])
    return json.loads(p.stdout)


def manifest():
    entries = []
    for repo, commit, path, roles in SOURCES:
        directory = ROOT / 'vendor' / repo / commit[:8] / path.split('/')[-1]
        content = (directory / 'SKILL.md').read_text()
        name = re.search(r'^name:\s*(\S+)\s*$', content, re.M).group(1)
        files = []
        for item in sorted(directory.rglob('*')):
            if item.is_symlink():
                raise ValueError('upstream_symlink_not_packaged')
            if item.is_file():
                files.append({'path': str(item.relative_to(directory)), 'bytes': item.stat().st_size,
                              'sha256': hashlib.sha256(item.read_bytes()).hexdigest()})
        entries.append({'name': name, 'repository': 'KKKKhazix/' + repo, 'commit': commit,
            'path': path, 'url': f'https://github.com/KKKKhazix/{repo}/tree/{commit}/{path}',
            'local_directory': str(directory.relative_to(ROOT)), 'files': files, 'bind_roles': roles,
            'availability': 'bind_with_multica_compatibility' if roles else 'catalog_only_requires_configuration'})
    result = {'schema_version': 1, 'workspace_id': RULES['workspace_id'], 'upstream_modified': False,
        'skills': entries, 'not_found_in_public_repositories': ['价格核验', '羊毛核实', '作者业务专用的信源巡检', '作者业务专用的开源巡检'],
        'scope': 'Multica personal workspace only; no global Codex skill installation or autoloop daemon'}
    atomic_json(LOCK, result)
    return result


def import_skills():
    data = manifest()
    receipt = json.loads(RECEIPTS.read_text()) if RECEIPTS.exists() else {'skills': {}}
    if receipt.get('pending'):
        raise RuntimeError('Reconcile the pending skill import before repeating a write.')
    existing = call('skill', 'list')
    if isinstance(existing, dict):
        existing = existing.get('skills', [])
    for skill in data['skills']:
        name = skill['name']
        if name in receipt['skills']:
            continue
        if any(x['name'] == name for x in existing):
            raise RuntimeError('Pre-existing skill needs review before adoption: ' + name)
        receipt['pending'] = {'name': name, 'url': skill['url']}
        atomic_json(RECEIPTS, receipt)
        result = call('skill', 'import', '--url', skill['url'], '--on-conflict', 'fail')
        if result.get('status') != 'created':
            raise RuntimeError('Skill import did not confirm creation: ' + name)
        native = result['skill']
        receipt['skills'][name] = {'id': native['id'], 'source_url': skill['url'],
                                  'supporting_file_count': len(native.get('files', []))}
        receipt.pop('pending')
        atomic_json(RECEIPTS, receipt)
        print('Imported', name, native['id'], flush=True)


def bind():
    receipt = json.loads(RECEIPTS.read_text())
    assert not receipt.get('pending')
    deployment = json.loads(STATE.read_text())
    for skill in json.loads(LOCK.read_text())['skills']:
        sid = receipt['skills'][skill['name']]['id']
        for role in skill['bind_roles']:
            aid = deployment['agents'][role]
            call('agent', 'skills', 'add', aid, '--skill-ids', sid)
    verified = {}
    for role, aid in deployment['agents'].items():
        rows = call('agent', 'skills', 'list', aid)
        if isinstance(rows, dict):
            rows = rows.get('skills', [])
        ids = {x.get('id') or x.get('skill_id') for x in rows}
        expected = {receipt['skills'][x['name']]['id'] for x in json.loads(LOCK.read_text())['skills'] if role in x['bind_roles']}
        assert expected <= ids, (role, expected, ids)
        verified[role] = [x.get('name') for x in rows]
    receipt['verified_bindings'] = verified
    atomic_json(RECEIPTS, receipt)
    print(json.dumps(verified, ensure_ascii=False, indent=2))


def verify_sources():
    receipt = json.loads(RECEIPTS.read_text())
    report = []
    for item in json.loads(LOCK.read_text())['skills']:
        native = call('skill', 'get', receipt['skills'][item['name']]['id'], '--with-content')
        native = native.get('skill', native)
        content = native.get('content', '')
        original = (ROOT / item['local_directory'] / 'SKILL.md').read_text()
        # Some server versions store only the Markdown body after frontmatter.
        body = re.sub(r'\A---\s*\n.*?\n---\s*\n', '', original, count=1, flags=re.S)
        assert content.strip() in {original.strip(), body.strip()}, ('primary_content_mismatch', item['name'], list(native))
        files = native.get('files', [])
        local = {f['path']: f for f in item['files']}
        actual_paths = set()
        for f in files:
            path = f.get('path') or f.get('file_path')
            value = f.get('content')
            assert path in local and isinstance(value, str), ('unexpected_or_missing_runtime_file', item['name'], path)
            assert path not in actual_paths, ('duplicate_runtime_file', item['name'], path)
            actual_paths.add(path)
            assert hashlib.sha256(value.encode()).hexdigest() == local[path]['sha256'], (item['name'], path)
        # URL imports retain the upstream's dotfile fixtures as supporting
        # content. They are public synthetic examples, not owner credentials.
        expected_paths = {path for path in local if Path(path).name.lower() != 'skill.md'}
        assert actual_paths == expected_paths, ('supporting_file_coverage_mismatch', item['name'], sorted(expected_paths-actual_paths))
        report.append({'name': item['name'], 'id': native['id'], 'commit': item['commit'],
                       'primary_body_matches_upstream': True, 'supporting_files_match_upstream': True,
                       'native_supporting_files': len(files)})
    atomic_json(ROOT / 'evidence/upstream-skills.json', {'skills': report, 'global_installation': False})
    print('Verified', len(report), 'native skills against pinned upstream content.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['manifest', 'import', 'bind', 'verify'])
    args = parser.parse_args()
    {'manifest': manifest, 'import': import_skills, 'bind': bind, 'verify': verify_sources}[args.command]()
