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

    def ensure_pr(self, job, data):
        marker='[relay-job:'+job['id']+']'
        prs=self.api('repos/'+self.repo+'/pulls?state=all&per_page=100')
        matches=[p for p in prs if marker in (p.get('body') or '')]
        if len(matches)>1:
            raise ValueError('ambiguous_pr')
        if matches:
            pr=matches[0]
            if pr['head']['sha'] != data['head']:
                # New development commit: only the same trusted branch may advance.
                branch=self.git('branch','--show-current')
                if pr['head']['ref'] != branch:
                    raise ValueError('pr_branch_changed')
                pr=self.api('repos/'+self.repo+'/pulls/'+str(pr['number']))
            if not pr['draft'] and not pr['merged']:
                self.command(['gh','pr','ready',str(pr['number']),'--repo',self.repo,'--undo'])
            return pr
        branch=self.git('branch','--show-current')
        if branch == 'main' or not branch.startswith('acceptance/'):
            raise ValueError('candidate_branch_not_allowed')
        body=marker+'\n\n'+self.rule.get('pr_description','实现个人事件简报生成，支持严重性别名、去重和确定性输出。')+'\n\n验证：独立 Multica 审查、GitHub Actions 快检与完整测试、合并后版本和报告核验。'
        return self.api('repos/'+self.repo+'/pulls','POST',{
            'title':self.rule.get('pr_title','完成事件简报生成并验收个人自动化闭环'),'head':branch,'base':'main','draft':True,'body':body})

    def quick_check(self,data):
        pr=self.api('repos/'+self.repo+'/pulls/'+str(data['pr']))
        if pr['head']['sha'] != data['head'] or pr['state']!='open':
            raise ValueError('quick_check_stale_pr')
        runs=self.api('repos/'+self.repo+'/actions/runs?event=pull_request&head_sha='+data['head']+'&per_page=100')['workflow_runs']
        matching=[r for r in runs if r['path']=='.github/workflows/ci.yml' and r['head_sha']==data['head']]
        if not matching:return False
        run=max(matching,key=lambda r:(r['run_number'],r['run_attempt']))
        if run['status']!='completed':return False
        jobs=self.api('repos/'+self.repo+'/actions/runs/'+str(run['id'])+'/jobs?filter=latest&per_page=100')['jobs']
        if not any(j['name']=='quick' and j['conclusion']=='success' for j in jobs):
            raise CIRejected('draft_quick_check_failed: '+run['html_url'])
        self.api('repos/'+self.repo+'/issues/'+str(data['pr'])+'/labels','POST',{'labels':['deliver']})
        return True

    def progress(self, job, data):
        number=str(data['pr'])
        pr=self.api('repos/'+self.repo+'/pulls/'+number)
        head=data['head']
        if pr['base']['repo']['full_name'] != self.repo or pr['head']['repo']['full_name'] != self.repo or pr['base']['ref'] != 'main':
            raise ValueError('pr_repository_or_base_changed')
        if pr['head']['sha'] != head or data.get('review_head') != head:
            return {'fact':'ci.stale_head','state':'blocked','data':{**data,'blocked':'head_changed'}}
        if pr['merged']:
            return self.deliver(data,pr['merge_commit_sha'])
        if pr['state'] != 'open':
            return {'fact':'ci.pr_closed','state':'blocked'}
        if 'deliver' not in [x['name'] for x in pr.get('labels',[])]:
            return {'fact':'ci.delivery_label_removed','state':'blocked'}
        self.git('fetch','origin','main')
        if self.git('rev-parse','origin/main') != data['base']:
            return {'fact':'ci.base_changed','state':'blocked','data':{**data,'blocked':'sync_main_then_review_again'}}
        if pr.get('mergeable') is False:
            return {'fact':'ci.merge_conflict','state':'blocked'}
        # Marking ready starts a fresh full CI run; watermark is persisted first.
        if 'ready_at' not in data:
            return {'fact':'ci.ready_intent','state':'ci','data':{**data,'ready_at':time.time()}}
        if pr['draft']:
            # GraphQL mutation is idempotent. Read back on the next tick.
            self.command(['gh','pr','ready',number,'--repo',self.repo])
            return None
        runs=self.api('repos/'+self.repo+'/actions/runs?event=pull_request&head_sha='+head+'&per_page=100')['workflow_runs']
        matching=[r for r in runs if r['path']=='.github/workflows/ci.yml' and r['head_sha']==head and
                  r['event']=='pull_request' and r['created_at'] >= self.iso(data['ready_at']-2)]
        if not matching:
            if time.time()-data['ready_at'] > self.rule.get('ci_timeout_seconds',900):
                if data.get('ci_selfheal'):
                    return {'fact':'ci.wait_exhausted','state':'blocked'}
                self.command(['gh','pr','ready',number,'--repo',self.repo,'--undo'])
                return {'fact':'ci.selfheal_once','state':'ci',
                        'data':{**data,'ci_selfheal':True,'ready_at':time.time()}}
            return None
        run=max(matching,key=lambda r:(r['run_number'],r['run_attempt']))
        if run['status'] != 'completed':
            if time.time()-data['ready_at'] > self.rule.get('ci_timeout_seconds',900):
                return {'fact':'ci.running_timeout','state':'blocked'}
            return None
        jobs=self.api('repos/'+self.repo+'/actions/runs/'+str(run['id'])+'/jobs?filter=latest&per_page=100')['jobs']
        actual={j['name']:j['conclusion'] for j in jobs}
        if run['conclusion'] != 'success' or any(actual.get(k) != 'success' for k in self.rule['required_jobs']):
            return self.return_failure(job,data,{'ci_run':run['id'],'jobs':actual,'head':head})
        if pr['mergeable'] is not True:
            return None
        # Durable merge intent; a lost response is always reconciled from the PR.
        if not data.get('merge_intent'):
            return {'fact':'ci.merge_intent','state':'ci','data':{**data,'merge_intent':True,'ci_run':run['id'],'jobs':actual}}
        if data.get('merge_sent'):
            # Prior request has unknown result. Never submit a second merge.
            return {'fact':'ci.merge_uncertain','state':'uncertain','data':data}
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
