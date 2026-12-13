import copy
from pathlib import Path
import unittest
from unittest.mock import Mock
import subprocess
import tempfile

from ci_control import CIRejected, GitHubCI, MainAdvanced


class GateFixture(GitHubCI):
    def __init__(self):
        super().__init__({'repository':'owner/repo','directory':'/tmp', 'required_jobs':['quick','full']},Path('/tmp'))
        self.calls=[]
        self.base='b'*40
        self.command = Mock(side_effect=AssertionError('unexpected command'))
        self.pr={'number':1,'base':{'repo':{'full_name':'owner/repo'},'ref':'main','sha':self.base},
                 'head':{'repo':{'full_name':'owner/repo'},'sha':'a'*40},'merged':False,
                 'state':'open','draft':False,'mergeable':True,'labels':[{'name':'deliver'}]}
        self.runs=[{'id':1,'path':'.github/workflows/ci.yml','head_sha':'a'*40,'event':'pull_request',
                    'created_at':'2026-11-14T01:00:01Z','run_number':1,'run_attempt':1,
                    'status':'completed','conclusion':'success','html_url':'https://example.invalid/run',
                    'pull_requests':[{'number':1,'head':{'sha':'a'*40},'base':{'ref':'main','sha':self.base}}]}]
        self.jobs = [
            {'name': name, 'id': index, 'conclusion': 'success', 'status': 'completed',
             'run_id': 1, 'run_attempt': 1, 'head_sha': 'a'*40}
            for index, name in enumerate(('quick', 'full'), 1)
        ]
        self.counts = {}

    def git(self,*args):
        return self.base if args[0]=='rev-parse' else ''

    def api(self,path,method='GET',body=None):
        self.calls.append((path,method,body))
        if '/actions/runs?' in path:
            return {'workflow_runs': self.runs, 'total_count': self.counts.get('runs', len(self.runs))}
        if '/jobs?' in path:
            return {'jobs': self.jobs, 'total_count': self.counts.get('jobs', len(self.jobs))}
        return self.pr


class GateTest(unittest.TestCase):
    def setUp(self):
        self.ci=GateFixture()
        self.ci.rule['ci_timeout_seconds'] = 10**12
        self.data={'pr':1,'head':'a'*40,'base':'b'*40,'review_head':'a'*40,'ready_at':1794618000}

    def test_current_review_and_all_jobs_allow_merge_intent(self):
        result=self.ci.progress({},self.data)
        self.assertEqual(result['fact'],'ci.merge_intent')
        self.assertEqual(result['data']['ci_attempt'], 1)
        self.assertEqual(self.ci.progress({}, result['data'])['fact'], 'ci.merge_send_required')
        self.assertFalse(any(c[1]=='PUT' for c in self.ci.calls))

    def assert_both_block(self, reason):
        with self.assertRaisesRegex(ValueError, reason):
            self.ci.quick_check(self.data)
        with self.assertRaisesRegex(ValueError, reason):
            self.ci.progress({}, self.data)
        self.assertTrue(all(method == 'GET' for _, method, _ in self.ci.calls))
        self.ci.command.assert_not_called()

    def test_quick_allows_draft_with_skipped_full_job(self):
        self.ci.pr['draft'] = True
        self.ci.jobs[-1]['conclusion'] = 'skipped'
        self.assertTrue(self.ci.quick_check(self.data))
        self.assertEqual(self.ci.calls[-1], ('repos/owner/repo/issues/1/labels', 'POST', {'labels': ['deliver']}))

    def test_another_pr_with_the_same_sha_cannot_supply_either_gate(self):
        other = copy.deepcopy(self.ci.runs[0])
        other['pull_requests'][0]['number'] = 2
        other.update(id=2, run_number=2)
        self.ci.runs = [other]
        self.assertFalse(self.ci.quick_check(self.data))
        self.assertIsNone(self.ci.progress({}, self.data))
        self.assertFalse(any('/jobs?' in path or method != 'GET' for path, method, _ in self.ci.calls))
        self.ci.runs.append(GateFixture().runs[0])
        self.assertEqual(self.ci.progress({}, self.data)['data']['ci_run'], 1)

    def test_newer_pending_run_prevents_fallback_to_previous_success(self):
        self.ci.runs.append(dict(self.ci.runs[0], id=2, run_number=2, status='in_progress'))
        self.assertFalse(self.ci.quick_check(self.data))
        self.assertIsNone(self.ci.progress({}, self.data))
        self.assertFalse(any('/jobs?' in path for path, _, _ in self.ci.calls))

    def test_unproven_latest_association_never_borrows_older_success(self):
        link = self.ci.runs[0]['pull_requests'][0]
        for links in (None, [], [{}], [link, dict(link, number=2)], [dict(link, head={'sha': 'c'*40})],
                      [dict(link, base={'ref': 'release', 'sha': self.data['base']})],
                      [dict(link, base={'ref': 'main', 'sha': 'c'*40})]):
            with self.subTest(links=links):
                self.ci.runs[1:] = [dict(self.ci.runs[0], id=2, run_number=2, pull_requests=links)]
                self.assert_both_block('ci_run_pr')

    def test_job_must_belong_to_the_selected_attempt_and_head(self):
        for field, wrong in [('run_attempt', 1), ('run_id', 2), ('head_sha', 'c'*40), ('status', 'queued')]:
            with self.subTest(field=field):
                self.ci = GateFixture()
                self.ci.runs[0]['run_attempt'] = 2
                for job in self.ci.jobs:
                    job['run_attempt'] = 2
                self.ci.jobs[0][field] = wrong
                self.assert_both_block('ci_job_scope')

    def test_same_name_success_cannot_hide_a_failure_in_either_order(self):
        self.ci.jobs.append(dict(self.ci.jobs[0], id=3, conclusion='failure'))
        self.assert_both_block('ci_job_ambiguous')
        self.ci.jobs.reverse()
        self.assert_both_block('ci_job_ambiguous')

    def test_unseen_results_fail_closed_without_counting_a_code_failure(self):
        for endpoint in ('runs', 'jobs'):
            with self.subTest(endpoint=endpoint):
                self.ci.counts = {endpoint: 101}
                self.assert_both_block('ci_results_incomplete')

    def test_missing_required_job_blocks_without_a_new_development_round(self):
        self.ci.jobs.pop()
        with self.assertRaisesRegex(ValueError, 'ci_job_missing'):
            self.ci.progress({}, self.data)

    def test_pr_changed_since_draft_creation(self):
        self.ci.pr['head']['repo']['full_name'] = 'other/repo'
        self.assert_both_block('pr_repository_or_base_changed')

    def test_return_to_draft_or_disappearing_run_cancels_pending_send(self):
        prior = self.ci.progress({}, self.data)['data']
        self.ci.pr['draft'] = True
        self.assertEqual(self.ci.progress({}, prior)['fact'], 'ci.returned_to_draft')
        self.ci.pr['draft'] = False
        self.ci.runs.clear()
        self.assertEqual(self.ci.progress({}, prior)['fact'], 'ci.run_disappeared')
        self.ci.command.assert_not_called()

    def test_only_confirmed_failures_request_code_changes(self):
        self.ci.runs[0]['conclusion'] = 'failure'
        self.ci.jobs[0]['conclusion'] = 'failure'
        with self.assertRaises(CIRejected):
            self.ci.quick_check(self.data)
        self.assertEqual(self.ci.progress({}, self.data)['fact'], 'ci.returned_for_fix')
        self.assertTrue(all(method == 'GET' for _, method, _ in self.ci.calls))

    def test_rerun_replaces_persisted_intent_before_allowing_send(self):
        prior = self.ci.progress({}, self.data)['data']
        self.ci.runs[0]['run_attempt'] = 2
        for job in self.ci.jobs:
            job['run_attempt'] = 2
        current = self.ci.progress({}, prior)
        self.assertEqual(current['fact'], 'ci.merge_intent')
        self.assertEqual(current['data']['ci_attempt'], 2)
        self.assertEqual(self.ci.progress({}, current['data'])['fact'], 'ci.merge_send_required')

    def test_lost_response_followed_by_rerun_does_not_restart_development(self):
        self.data.update(merge_sent=True, merge_intent=True)
        self.ci.jobs[0]['conclusion'] = 'failure'
        self.ci.pr['draft'] = True
        self.assertEqual(self.ci.progress({}, self.data)['state'], 'uncertain')
        self.assertEqual(len(self.ci.calls), 1)
        self.ci.command.assert_not_called()
        self.ci.pr.update(merged=True, merge_commit_sha='d'*40)
        self.ci.deliver = Mock(return_value={'state': 'queued'})
        self.assertEqual(self.ci.progress({}, self.data)['state'], 'queued')
        self.ci.deliver.assert_called_once_with(self.data, 'd'*40)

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
