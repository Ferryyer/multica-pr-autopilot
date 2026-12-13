"""GitHub delivery gate for explicitly bound personal repositories.

Trusted policy lives outside the candidate branch. Never runs candidate hooks or
accepts CI/review results for a different head. Merge loss is read back, not replayed.
"""
import hashlib
import html
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import quote


class CIRejected(ValueError):
    """A confirmed CI failure eligible for bounded code correction."""


class MainAdvanced(ValueError):
    """The candidate must be brought onto trusted current main before review."""


class GitHubCI:
    def __init__(self, rule, root):
        self.rule, self.root = rule, root
        self.repo = rule['repository']
        if not re.fullmatch(r'[\w.-]+/[\w.-]+', self.repo):
            raise ValueError('untrusted_repository')
        self.directory = Path(rule['directory'])

    def command(self, argv, timeout=60):
        p = subprocess.run(argv, cwd=self.directory, capture_output=True, text=True, timeout=timeout)
        if p.returncode:
            raise RuntimeError(p.stderr[:1000])
        return p.stdout.strip()

    def git(self, *args):
        return self.command(['git','-c','core.hooksPath=/dev/null',*args])

    def gh(self, *args):
        raw = self.command(['gh',*args])
        return json.loads(raw) if raw else None

    def api(self, path, method='GET', body=None):
        argv=['gh','api','--method',method,path]
        if body is not None:
            p=subprocess.run(argv+['--input','-'],input=json.dumps(body),cwd=self.directory,
                             capture_output=True,text=True,timeout=60)
            if p.returncode:
                raise RuntimeError(p.stderr[:1000])
            return json.loads(p.stdout) if p.stdout.strip() else None
        return self.gh(*argv[1:])

    def validate_head(self, head):
        if not isinstance(head,str) or not re.fullmatch('[0-9a-f]{40}',head):
            raise ValueError('full_head_sha_required')
        self.git('fetch','origin','main')
        if self.git('rev-parse','HEAD') != head:
            # Workspace permissions intentionally protect .git. A developer may
            # push from a disposable clone; import that commit only if EVERY
            # tracked working file already equals its tree. No checkout/reset.
            branch=self.git('branch','--show-current')
            if not branch.startswith('acceptance/'):
                raise ValueError('working_head_changed')
            self.git('fetch','origin',branch)
            if self.git('rev-parse','FETCH_HEAD') != head or self.git('diff',head,'--'):
                raise ValueError('remote_commit_does_not_match_worktree')
            self.require_current_main(head)
            changed=self.git('diff','--name-only','origin/main',head).splitlines()
            if not changed or any(x not in self.rule['allowed_paths'] for x in changed):
                raise ValueError('candidate_outside_trusted_paths')
            old=self.git('rev-parse','HEAD')
            self.git('update-ref','refs/heads/'+branch,head,old)
            self.git('read-tree',head)
        if self.git('status','--porcelain'):
            raise ValueError('dirty_candidate')
        self.require_current_main(head)
        changed=self.git('diff','--name-only','origin/main',head).splitlines()
        if not changed or any(x not in self.rule['allowed_paths'] for x in changed):
            raise ValueError('candidate_outside_trusted_paths')
        # GitHub must possess this exact commit before any review or delivery.
        remote=self.api('repos/'+self.repo+'/commits/'+head)
        if remote['sha'] != head:
            raise ValueError('remote_head_missing')

    def require_current_main(self,head):
        p=subprocess.run(['git','merge-base','--is-ancestor','origin/main',head],cwd=self.directory,
                         capture_output=True,text=True,timeout=30)
        if p.returncode==1:
            raise MainAdvanced('candidate_must_sync_current_main:'+self.git('rev-parse','origin/main'))
        if p.returncode:
            raise RuntimeError(p.stderr[:500])

    def candidate_branch(self):
        branch = self.git('branch', '--show-current')
        if not branch.startswith('acceptance/') or not branch.removeprefix('acceptance/'):
            raise ValueError('candidate_branch_not_allowed')
        return branch

    def marked_pr_number(self, marker, branch):
        """Check the global job marker, including closed PRs and other branches."""
        endpoint = f'repos/{self.repo}/pulls?state=all&sort=created&direction=desc&per_page=100'

        def read_page(page):
            rows = self.api(f'{endpoint}&page={page}')
            if not isinstance(rows, list) or len(rows) > 100:
                raise ValueError('pr_list_incomplete')
            snapshot = []
            for row in rows:
                if (not isinstance(row, dict) or type(row.get('number')) is not int
                        or row['number'] <= 0 or 'body' not in row
                        or not isinstance(row['body'], (str, type(None)))
                        or row.get('state') not in ('open', 'closed')):
                    raise ValueError('pr_list_incomplete')
                marked = marker in (row['body'] or '')
                if row['state'] == 'open' and not marked:
                    head = row.get('head')
                    if not isinstance(head, dict) or not isinstance(head.get('ref'), str):
                        raise ValueError('pr_list_incomplete')
                    if head['ref'] == branch:
                        repo = head.get('repo')
                        if not isinstance(repo, dict) or not repo.get('full_name'):
                            raise ValueError('pr_list_incomplete')
                        if repo['full_name'] == self.repo:
                            raise ValueError('pr_branch_already_in_use')
                snapshot.append((row['number'], marked, row['state']))
            return snapshot

        seen, matches = set(), []
        for page in range(1, 12):
            rows = read_page(page)
            if page == 1:
                first = rows
            if page == 11 and rows:
                raise ValueError('pr_list_incomplete')
            for number, marked, _ in rows:
                if number in seen:
                    raise ValueError('pr_list_incomplete')
                seen.add(number)
                if marked:
                    matches.append(number)
            if len(rows) < 100:
                break
        if page > 1 and read_page(1) != first:
            raise ValueError('pr_list_changed')
        if len(matches) > 1:
            raise ValueError('ambiguous_pr')
        return matches[0] if matches else None

    def managed_pr(self, job, data, number, branch):
        """List responses omit merged. Validate the detail before a draft transition."""
        if type(number) is not int or number <= 0:
            raise ValueError('invalid_pr_number')
        marker = '[relay-job:' + job['id'] + ']'
        pr = self.api(f'repos/{self.repo}/pulls/{number}')
        try:
            if (type(pr['number']) is not int or pr['number'] != number
                    or pr['state'] != 'open' or pr['merged'] is not False
                    or type(pr['draft']) is not bool
                    or not isinstance(pr['body'], str) or pr['body'].splitlines()[:1] != [marker]
                    or pr['base']['repo']['full_name'] != self.repo or pr['base']['ref'] != 'main'
                    or pr['base']['sha'] != data['base'] or pr['head']['repo']['full_name'] != self.repo
                    or pr['head']['ref'] != branch or pr['head']['sha'] != data['head']
                    or pr['html_url'] != f'https://github.com/{self.repo}/pull/{number}'):
                raise ValueError('pr_identity_or_state_changed')
        except (KeyError, TypeError) as exc:
            raise ValueError('pr_identity_or_state_changed') from exc
        return pr

    def prepare_pr(self, job, data):
        """Read and bind the candidate before the relay commits a write intent."""
        branch = self.candidate_branch()
        if branch != data.get('pr_branch', branch) or self.git('rev-parse', 'HEAD') != data['head']:
            raise ValueError('pr_branch_changed')
        number = self.marked_pr_number('[relay-job:' + job['id'] + ']', branch)
        if 'pr' in data and (type(data['pr']) is not int or data['pr'] != number):
            raise ValueError('pr_marker_or_number_changed')
        intent = {'operation': 'create', 'repository': self.repo, 'branch': branch,
                  'head': data['head'], 'base': data['base']}
        if number is not None:
            pr = self.managed_pr(job, data, number, branch)
            if pr['draft']:
                return None, pr
            intent.update(operation='redraft', number=number)
        else:
            for ref, sha in ((branch, data['head']), ('main', data['base'])):
                target = self.api(f'repos/{self.repo}/git/ref/heads/{quote(ref, safe="/")}')
                if (not isinstance(target, dict) or target.get('ref') != 'refs/heads/' + ref
                        or not isinstance(target.get('object'), dict)
                        or target['object'].get('type') != 'commit' or target['object'].get('sha') != sha):
                    raise ValueError('pr_ref_changed')
        return intent, None

    def send_pr(self, job, data, intent):
        """One attempt only. A response is confirmed by a separate detail read."""
        branch = intent['branch']
        if intent['operation'] == 'redraft':
            number = intent['number']
            self.command(['gh', 'pr', 'ready', str(number), '--repo', self.repo, '--undo'])
        elif intent['operation'] == 'create':
            marker = '[relay-job:' + job['id'] + ']'
            description = self.rule.get('pr_description', '实现个人事件简报生成，支持严重性别名、去重和确定性输出。')
            result = self.api('repos/' + self.repo + '/pulls', 'POST', {
                'title': self.rule.get('pr_title', '完成事件简报生成并验收个人自动化闭环'),
                'head': branch, 'base': 'main', 'draft': True,
                'body': marker + '\n\n' + description + '\n\n验证：独立 Multica 审查、GitHub Actions 快检与完整测试、合并后版本和报告核验。',
            })
            number = result['number']
        else:
            raise ValueError('unknown_pr_operation')
        pr = self.managed_pr(job, data, number, branch)
        if not pr['draft']:
            raise ValueError('pr_draft_unconfirmed')
        return pr

    def read_pr(self, data):
        pr = self.api('repos/'+self.repo+'/pulls/'+str(data['pr']))
        if (pr['number'] != data['pr'] or pr['base']['repo']['full_name'] != self.repo
                or pr['head']['repo']['full_name'] != self.repo or pr['base']['ref'] != 'main'):
            raise ValueError('pr_repository_or_base_changed')
        return pr

    def action_rows(self, query, key):
        """Read complete, bounded Actions pages before selecting any evidence."""
        size, limit = 100, 1000
        endpoint = f'repos/{self.repo}/actions/runs{query}&per_page={size}'

        def read_page(page):
            response = self.api(f'{endpoint}&page={page}')
            if not isinstance(response, dict) or key not in response or 'total_count' not in response:
                raise ValueError('ci_results_incomplete')
            count, rows = response.get('total_count'), response.get(key)
            if (type(count) is not int or not 0 <= count <= limit
                    or not isinstance(rows, list)
                    or len(rows) != min(size, count - (page - 1) * size)):
                raise ValueError('ci_results_incomplete')
            if any(not isinstance(row, dict) or type(row.get('id')) is not int or row['id'] <= 0
                   for row in rows):
                raise ValueError('ci_results_incomplete')
            return count, rows

        count, first = read_page(1)
        results = list(first)
        for page in range(2, (count + size - 1) // size + 1):
            current, rows = read_page(page)
            if current != count:
                raise ValueError('ci_results_incomplete')
            results.extend(rows)
        if len({row['id'] for row in results}) != count:
            raise ValueError('ci_results_incomplete')
        if count > size:
            # Catch a shifted window or rerun while reading subsequent pages.
            # Ignore unrelated metadata such as a repository's current stars.
            fields = ('id', 'name', 'path', 'event', 'created_at', 'run_number', 'run_id',
                      'run_attempt', 'head_sha', 'pull_requests', 'status', 'conclusion')
            current, again = read_page(1)
            if current != count or any(a.get(k) != b.get(k) for a, b in zip(first, again, strict=True) for k in fields):
                raise ValueError('ci_results_incomplete')
        return results

    def latest_run(self, data, since=None):
        runs = self.action_rows('?event=pull_request&head_sha='+data['head'], 'workflow_runs')
        candidates = [r for r in runs if r['path'] == '.github/workflows/ci.yml'
                      and r['head_sha'] == data['head'] and r['event'] == 'pull_request'
                      and (since is None or r['created_at'] >= self.iso(since))]
        for run in sorted(candidates, key=lambda r: (r['run_number'], r['run_attempt']), reverse=True):
            links = run.get('pull_requests')
            if not isinstance(links, list) or not links or any(
                    not isinstance(p, dict) or type(p.get('number')) is not int for p in links):
                raise ValueError('ci_run_pr_unverified')
            if all(p['number'] != data['pr'] for p in links):
                continue
            link = links[0]
            if (len(links) != 1 or (link.get('head') or {}).get('sha') != data['head']
                    or (link.get('base') or {}).get('ref') != 'main'
                    or (link.get('base') or {}).get('sha') != data['base']):
                raise ValueError('ci_run_pr_mismatch')
            return run
        return None

    def job_results(self, run, required):
        jobs = self.action_rows('/'+str(run['id'])+'/jobs?filter=latest', 'jobs')
        results = {}
        for job in jobs:
            name = job['name']
            if name not in required:
                continue
            if name in results:
                raise ValueError('ci_job_ambiguous')
            if (job.get('run_id') != run['id'] or job.get('run_attempt') != run['run_attempt']
                    or job.get('head_sha') != run['head_sha'] or job.get('status') != 'completed'):
                raise ValueError('ci_job_scope_unverified')
            results[name] = job['conclusion']
        if not results or set(results) != set(required):
            raise ValueError('ci_job_missing')
        return results

    def quick_check(self,data):
        pr = self.read_pr(data)
        if pr['head']['sha'] != data['head'] or pr['base']['sha'] != data['base'] or pr['state'] != 'open':
            raise ValueError('quick_check_stale_pr')
        run = self.latest_run(data)
        if not run or run['status'] != 'completed':
            return False
        jobs = self.job_results(run, ['quick'])
        if run['conclusion'] != 'success' or jobs['quick'] != 'success':
            raise CIRejected('draft_quick_check_failed: '+run['html_url'])
        self.api('repos/'+self.repo+'/issues/'+str(data['pr'])+'/labels','POST',{'labels':['deliver']})
        return True

    def progress(self, job, data, *, scope_current=None):
        number=str(data['pr'])
        pr = self.read_pr(data)
        head=data['head']
        if data.get('merge_sent') and not pr['merged']:
            # A lost response takes precedence over subsequent CI and label changes.
            return {'fact':'ci.merge_uncertain','state':'uncertain','data':data}
        if pr['head']['sha'] != head or data.get('review_head') != head:
            return {'fact':'ci.stale_head','state':'blocked','data':{**data,'blocked':'head_changed'}}
        if pr['merged']:
            if (job.get('version') != job.get('consumed_version')
                    or (scope_current is not None and not scope_current())):
                return {'fact': 'events.after_merge', 'state': 'blocked',
                        'data': {**data, 'merge_sha': pr['merge_commit_sha'], 'blocked': 'events_after_merge'}}
            return self.deliver(data,pr['merge_commit_sha'])
        if pr['state'] != 'open':
            return {'fact':'ci.pr_closed','state':'blocked'}
        if 'deliver' not in [x['name'] for x in pr.get('labels',[])]:
            return {'fact':'ci.delivery_label_removed','state':'blocked'}
        self.git('fetch','origin','main')
        if pr['base']['sha'] != data['base'] or self.git('rev-parse','origin/main') != data['base']:
            return {'fact':'ci.base_changed','state':'blocked','data':{**data,'blocked':'sync_main_then_review_again'}}
        if pr.get('mergeable') is False:
            return {'fact':'ci.merge_conflict','state':'blocked'}
        # Marking ready starts a fresh full CI run; watermark is persisted first.
        if 'ready_at' not in data:
            return {'fact':'ci.ready_intent','state':'ci','data':{**data,'ready_at':time.time()}}
        if pr['draft']:
            if data.get('merge_intent'):
                return {'fact': 'ci.returned_to_draft', 'state': 'blocked'}
            # GraphQL mutation is idempotent. Read back on the next tick.
            self.command(['gh','pr','ready',number,'--repo',self.repo])
            return None
        run = self.latest_run(data, since=data['ready_at']-2)
        if not run:
            if data.get('merge_intent'):
                return {'fact': 'ci.run_disappeared', 'state': 'blocked'}
            if time.time()-data['ready_at'] > self.rule.get('ci_timeout_seconds',900):
                if data.get('ci_selfheal'):
                    return {'fact':'ci.wait_exhausted','state':'blocked'}
                self.command(['gh','pr','ready',number,'--repo',self.repo,'--undo'])
                return {'fact':'ci.selfheal_once','state':'ci',
                        'data':{**data,'ci_selfheal':True,'ready_at':time.time()}}
            return None
        if run['status'] != 'completed':
            if time.time()-data['ready_at'] > self.rule.get('ci_timeout_seconds',900):
                return {'fact':'ci.running_timeout','state':'blocked'}
            return None
        actual = self.job_results(run, self.rule['required_jobs'])
        evidence = {'ci_run': run['id'], 'ci_attempt': run['run_attempt'], 'jobs': actual}
        if run['conclusion'] != 'success' or any(value != 'success' for value in actual.values()):
            return self.return_failure(job, data, {**evidence, 'head': head})
        if pr['mergeable'] is not True:
            return None
        # Durable merge intent; a lost response is always reconciled from the PR.
        if not data.get('merge_intent') or any(data.get(k) != v for k, v in evidence.items()):
            return {'fact': 'ci.merge_intent', 'state': 'ci', 'data': {**data, **evidence, 'merge_intent': True}}
        return {'fact':'ci.merge_send_required','state':'merge_pending','data':data}

    @staticmethod
    def return_failure(job,data,evidence):
        rounds=job.get('rounds',0)+1
        return {'fact':'ci.returned_for_fix','state':'queued' if rounds < 3 else 'blocked',
                'phase':'develop','rounds':rounds,'data':{**data,'feedback':evidence}}

    @staticmethod
    def iso(timestamp):
        import datetime
        return datetime.datetime.fromtimestamp(timestamp,datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    def merge(self,data):
        return self.api('repos/'+self.repo+'/pulls/'+str(data['pr'])+'/merge','PUT',
                        {'sha':data['head'],'merge_method':'merge'})

    def deliver(self,data,merge_sha):
        self.git('fetch','origin','main')
        self.git('merge-base','--is-ancestor',merge_sha,'origin/main')
        self.git('merge-base','--is-ancestor',data['head'],merge_sha)
        # This fixture has one allowed source module. The merged module is run in
        # a fresh, isolated sandbox without owner credentials or model access.
        source=self.git('show',merge_sha+':demo/brief.py')+'\n'
        release=Path(self.rule['release_dir'])
        release.mkdir(parents=True,exist_ok=True,mode=0o700)
        import tempfile
        with tempfile.TemporaryDirectory(prefix='personal-ci-') as temp:
            path=Path(temp)
            (path/'brief.py').write_text(source)
            (path/'input.json').write_text(json.dumps(self.rule['business_input']))
            runner=('import json; import brief; events=json.load(open("input.json")); '
                    'print(json.dumps({"report":brief.summarize(events),"markdown":'+
                    ('brief.to_markdown(events)' if self.rule.get('markdown_export') else 'None')+'},sort_keys=True))')
            # Same installed Codex sandbox as agent runtime, no network.
            p=subprocess.run(['codex','-c','default_permissions=":read-only"','sandbox',
                '-P',':read-only','--','python3','-I','-c',
                'import sys;sys.path.insert(0,'+repr(temp)+');'+runner],cwd=temp,
                capture_output=True,text=True,timeout=30)
            if p.returncode:
                raise RuntimeError('release_sandbox_failed:'+p.stderr[:500])
            output=json.loads(p.stdout);report=output['report'];markdown=output['markdown']
        if report != self.rule['expected_report']:
            raise ValueError('business_output_mismatch')
        blob=(json.dumps(report,ensure_ascii=False,indent=2)+'\n').encode()
        version={'head':data['head'],'merge_sha':merge_sha,'ci_run':data['ci_run'],
                 'repository':self.repo,'pr':data['pr'],'report_sha256':hashlib.sha256(blob).hexdigest()}
        if 'ci_attempt' in data:
            version['ci_attempt'] = data['ci_attempt']
        if self.rule.get('markdown_export'):
            if markdown!=self.rule['expected_markdown']:
                raise ValueError('markdown_business_output_mismatch')
            version['markdown_sha256']=hashlib.sha256(markdown.encode()).hexdigest()
            tmp=release/'report.md.tmp';tmp.write_text(markdown);tmp.replace(release/'report.md')
        for name,content in [('report.json',blob),('version.json',json.dumps(version,indent=2).encode())]:
            tmp=release/(name+'.tmp');tmp.write_bytes(content);tmp.replace(release/name)
        page='<meta charset="utf-8"><title>个人事件简报 · 闭环验收</title><h1>个人事件简报</h1><pre>'+html.escape(blob.decode())+'</pre><p>合并版本：'+merge_sha+'</p>'
        (release/'index.html').write_text(page)
        # Verify bytes after publishing, not just a successful write return.
        if hashlib.sha256((release/'report.json').read_bytes()).hexdigest()!=version['report_sha256']:
            raise ValueError('published_checksum_mismatch')
        return {'fact':'delivery.published','state':'queued','phase':'verify',
                'data':{**data,'merge_sha':merge_sha,'version':version}}
