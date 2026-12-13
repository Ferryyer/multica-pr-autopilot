import copy
from pathlib import Path
import unittest
import subprocess
import tempfile

from ci_control import GitHubCI,MainAdvanced


class GateFixture(GitHubCI):
    def __init__(self):
        super().__init__({'repository':'owner/repo','directory':'/tmp', 'required_jobs':['quick','full']},Path('/tmp'))
        self.calls=[]
        self.pr={'base':{'repo':{'full_name':'owner/repo'},'ref':'main'},
                 'head':{'repo':{'full_name':'owner/repo'},'sha':'a'*40},'merged':False,
                 'state':'open','draft':False,'mergeable':True,'labels':[{'name':'deliver'}]}
        self.runs=[{'id':1,'path':'.github/workflows/ci.yml','head_sha':'a'*40,'event':'pull_request',
                    'created_at':'2026-11-14T01:00:01Z','run_number':1,'run_attempt':1,
                    'status':'completed','conclusion':'success'}]
        self.jobs=[{'name':'quick','conclusion':'success'},{'name':'full','conclusion':'success'}]
        self.base='b'*40

    def git(self,*args):
        return self.base if args[0]=='rev-parse' else ''

    def api(self,path,method='GET',body=None):
        self.calls.append((path,method,body))
        if '/actions/runs?' in path:return {'workflow_runs':self.runs}
        if '/jobs?' in path:return {'jobs':self.jobs}
        return self.pr


class GateTest(unittest.TestCase):
    def setUp(self):
        self.ci=GateFixture()
        self.data={'pr':1,'head':'a'*40,'base':'b'*40,'review_head':'a'*40,'ready_at':1794618000}

    def test_current_review_and_all_jobs_allow_merge_intent(self):
        result=self.ci.progress({},self.data)
        self.assertEqual(result['fact'],'ci.merge_intent')
        self.assertFalse(any(c[1]=='PUT' for c in self.ci.calls))

    def test_old_head_review_never_allows_merge(self):
        self.data['review_head']='c'*40
        self.assertEqual(self.ci.progress({},self.data)['state'],'blocked')

    def test_skipped_missing_or_failed_full_job_is_not_success(self):
        for state in ('skipped','failure',None):
            with self.subTest(state=state):
                self.ci.jobs[-1]['conclusion']=state
                result=self.ci.progress({},self.data)
                self.assertEqual(result['state'],'queued')
                self.assertEqual(result['phase'],'develop')
                self.assertNotIn('merge_intent',result['data'])

    def test_old_checks_or_other_workflow_do_not_satisfy_ready_watermark(self):
        self.ci.rule['ci_timeout_seconds']=10**12
        self.ci.runs[0]['created_at']='2020-01-01T00:00:00Z'
        self.assertIsNone(self.ci.progress({},self.data))
        self.ci.runs[0]['created_at']='2026-11-14T01:00:01Z'
        self.ci.runs[0]['path']='other.yml'
        self.assertIsNone(self.ci.progress({},self.data))

    def test_third_ci_failure_stops_instead_of_infinite_fix_loop(self):
        self.ci.jobs[-1]['conclusion']='failure'
        self.assertEqual(self.ci.progress({'rounds':2},self.data)['state'],'blocked')

    def test_removing_delivery_label_stops_merge(self):
        self.ci.pr['labels']=[]
        self.assertEqual(self.ci.progress({},self.data)['fact'],'ci.delivery_label_removed')

    def test_base_changes_invalidate_delivery(self):
        self.ci.base='d'*40
        self.assertEqual(self.ci.progress({},self.data)['fact'],'ci.base_changed')

    def test_unknown_merge_response_not_replayed(self):
        self.data.update(merge_intent=True,merge_sent=True)
        self.assertEqual(self.ci.progress({},self.data)['state'],'uncertain')

    def test_foreign_repo_or_base_is_rejected(self):
        self.ci.pr['base']['ref']='untrusted'
        with self.assertRaisesRegex(ValueError,'base_changed'):
            self.ci.progress({},self.data)


class CommitImportTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.work=self.root/'work';self.work.mkdir()
        self.run_git(self.work,'init','-b','main')
        self.run_git(self.work,'config','user.name','Acceptance')
        self.run_git(self.work,'config','user.email','acceptance@example.invalid')
        (self.work/'module.py').write_text('value = 1\n')
        self.run_git(self.work,'add','module.py');self.run_git(self.work,'commit','-m','baseline')
        self.base=self.run_git(self.work,'rev-parse','HEAD')
        origin=self.root/'origin.git'
        self.run_git(self.root,'clone','--bare',str(self.work),str(origin))
        self.run_git(self.work,'remote','add','origin',str(origin))
        self.run_git(self.work,'checkout','-b','acceptance/task')
        disposable=self.root/'disposable'
        self.run_git(self.root,'clone',str(origin),str(disposable))
        self.run_git(disposable,'config','user.name','Acceptance')
        self.run_git(disposable,'config','user.email','acceptance@example.invalid')
        self.run_git(disposable,'checkout','-b','acceptance/task')
        (disposable/'module.py').write_text('value = 2\n')
        self.run_git(disposable,'commit','-am','candidate')
        self.run_git(disposable,'push','origin','acceptance/task')
        self.head=self.run_git(disposable,'rev-parse','HEAD')
        self.ci=GitHubCI({'repository':'owner/repo','directory':str(self.work),'allowed_paths':['module.py']},self.root)
        self.ci.api=lambda path:{'sha':self.head}

    @staticmethod
    def run_git(cwd,*args):
        return subprocess.run(['git',*args],cwd=cwd,check=True,capture_output=True,text=True).stdout.strip()

    def test_protected_git_commit_import_requires_exact_worktree_bytes(self):
        (self.work/'module.py').write_text('value = 2\n')
        self.ci.validate_head(self.head)
        self.assertEqual((self.work/'module.py').read_text(),'value = 2\n')
        self.assertEqual(self.run_git(self.work,'rev-parse','HEAD'),self.head)
        self.assertEqual(self.run_git(self.work,'status','--porcelain'),'')

    def test_mismatching_worktree_is_preserved_without_adopting_commit(self):
        (self.work/'module.py').write_text('value = 99\n')
        with self.assertRaisesRegex(ValueError,'does_not_match_worktree'):
            self.ci.validate_head(self.head)
        self.assertEqual(self.run_git(self.work,'rev-parse','HEAD'),self.base)
        self.assertEqual((self.work/'module.py').read_text(),'value = 99\n')

    def test_new_main_returns_candidate_without_overwriting_business_edits(self):
        disposable=self.root/'disposable'
        self.run_git(disposable,'checkout','main')
        (disposable/'policy.txt').write_text('trusted main change\n')
        self.run_git(disposable,'add','policy.txt');self.run_git(disposable,'commit','-m','main advanced')
        self.run_git(disposable,'push','origin','main')
        (self.work/'module.py').write_text('value = 2\n')
        with self.assertRaisesRegex(MainAdvanced,'must_sync_current_main'):
            self.ci.validate_head(self.head)
        self.assertEqual((self.work/'module.py').read_text(),'value = 2\n')
        self.assertEqual(self.run_git(self.work,'rev-parse','HEAD'),self.base)


if __name__=='__main__':
    unittest.main()
