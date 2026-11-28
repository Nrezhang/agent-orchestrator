"""Whole delivery flow through detached fake Codex sessions and a local Git remote."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_orchestrator import commands, engine
from agent_orchestrator.store import Store


CODEX = r'''
import json, os, re, subprocess, sys
from pathlib import Path
prompt = sys.stdin.read()
print(json.dumps({'type':'thread.started','thread_id':'fake-' + str(os.getpid())}), flush=True)
if 'You are the engineering lead' in prompt:
    if 'Extend alpha' in prompt:
        groups = [{'id':os.environ['DELIVERY_ALPHA'], 'criteria':'Alpha supports v2',
            'tasks':[{'title':'Extend alpha','skill':'implementation','prompt':'FILE:alpha.txt CONTENT:alpha-v2'}]}]
    else:
        groups = [{'title':name.title(), 'criteria':name + ' works independently',
            'tasks':[{'title':'Implement '+name,'skill':'implementation',
                      'prompt':'FILE:'+name+'.txt CONTENT:'+name+'-v1'}]} for name in ('alpha','beta')]
    if 'Add a search box to the dashboard' in prompt or 'Keep this request in one feature PR.' in prompt:
        groups = [{'title':'Dashboard search','criteria':'Search works end to end',
                   'tasks':[task for group in groups for task in group['tasks']]}]
    final = json.dumps({'features':groups,'review_skill':'qa'})
elif 'independent reviewer' in prompt:
    assert not subprocess.check_output(['git','status','--porcelain']).strip()
    malformed = Path(os.environ['DELIVERY_PRS']).with_name('malformed-review')
    if os.environ.get('DELIVERY_MALFORMED_REVIEW') and not malformed.exists():
        malformed.write_text('attempted')
        print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'invalid review'}}), flush=True)
        print(json.dumps({'type':'turn.completed'}), flush=True)
        sys.exit(0)
    marker = Path(os.environ['DELIVERY_PRS']).with_name('failed-review')
    if os.environ.get('DELIVERY_FAIL_COMBINED') and 'Acceptance criteria: alpha works independently' in prompt and not marker.exists():
        marker.write_text('reviewed')
        final = json.dumps({'verdict':'fail','findings':['Combined behavior must use alpha-v2']})
    else:
        final = json.dumps({'verdict':'pass','findings':[]})
else:
    interrupted = Path(os.environ['DELIVERY_PRS']).with_name('interrupted-worker')
    if os.environ.get('DELIVERY_NETWORK_ONCE') and not interrupted.exists():
        interrupted.write_text('attempted')
        print(json.dumps({'type':'error', 'message':'Network stream disconnected temporarily'}), flush=True)
        sys.exit(1)
    match = re.search(r'FILE:(\S+) CONTENT:(\S+)', prompt)
    if 'Task: Integration: Alpha' in prompt:
        path, content = 'alpha.txt', 'alpha-v2'
    else:
        assert match, prompt
        path, content = match.groups()
    Path(path).write_text(content+'\n')
    final = json.dumps({'files':[path], 'summary':'Implemented intended changes.'})
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':final}}), flush=True)
print(json.dumps({'type':'turn.completed','usage':{'input_tokens':10,'cached_input_tokens':0,'output_tokens':5}}), flush=True)
'''

GIT = r'''
import os, sys
args = sys.argv[1:]
if args and args[0] in ('push','fetch','ls-remote'):
    assert 'origin' in args, 'Only the disposable fixture remote is permitted'
    args[args.index('origin')] = os.environ['DELIVERY_REMOTE']
os.execv(os.environ['DELIVERY_GIT'], ['git', *args])
'''

GH = r'''
import fcntl, json, os, sys
from pathlib import Path
args = sys.argv[1:]
assert args[:2] in (['pr','list'], ['pr','create'], ['pr','ready'], ['pr','edit']), args
head = args[args.index('--head')+1] if '--head' in args else None
path = Path(os.environ['DELIVERY_PRS'])
with path.open('a+') as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
    handle.seek(0)
    prs = json.loads(handle.read() or '[]')
    matches = [item for item in prs if item['headRefName']==head]
    if args[1] in ('ready', 'edit'):
        item = next(item for item in prs if item['url']==args[2])
        if args[1]=='ready':
            item['isDraft'] = '--undo' in args
        else:
            item['body'] = Path(args[args.index('--body-file')+1]).read_text()
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps(prs))
        sys.exit(0)
    if args[1]=='list':
        print(json.dumps(matches))
    else:
        assert not matches, 'A duplicate PR was attempted'
        item = {'url':'https://github.com/fixture/project/pull/'+str(len(prs)+1),
                'state':'OPEN','headRefName':head,'baseRefName':args[args.index('--base')+1], 'isCrossRepository':False, 'isDraft':'--draft' in args, 'body':Path(args[args.index('--body-file')+1]).read_text()}
        prs.append(item)
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps(prs))
        handle.flush()
        print(item['url'])
'''


class Delivery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='overseer-delivery-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.real_git = shutil.which('git')
        self.repo = self.root / 'project'
        self.repo.mkdir()
        bindir = self.root / 'bin'
        bindir.mkdir()
        for name, script in (('codex', CODEX), ('git', GIT), ('gh', GH), ('npx', 'raise RuntimeError("No network in delivery tests")')):
            path = bindir / name
            path.write_text('#!' + sys.executable + '\n' + script)
            path.chmod(0o755)
        self.environment = patch.dict(os.environ, {
            'HOME': str(self.root / 'home'), 'CODEX_HOME': str(self.root / 'codex'),
            'AGENT_ORCHESTRATOR_HOME': str(self.root / 'state'),
            'AGENT_ORCHESTRATOR_SKILLS_ROOT': str(self.root / 'overseer checkout'),
            'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_COUNT': '0',
            'PATH': str(bindir) + os.pathsep + os.environ['PATH'],
            'DELIVERY_GIT': self.real_git, 'DELIVERY_REMOTE': str(self.root / 'remote.git'),
            'DELIVERY_PRS': str(self.root / 'prs.json'),
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.git('init','-b','main')
        self.git('config','user.name','Fixture')
        self.git('config','user.email','fixture@example.invalid')
        self.git('remote','add','origin','https://github.com/fixture/project.git')
        subprocess.run([self.real_git, 'init', '--bare', str(self.root / 'remote.git')], check=True, capture_output=True)
        for name in ('find-skills','implementation','qa'):
            directory = self.root / 'overseer checkout/.agents/skills' / name
            directory.mkdir(parents=True)
            (directory / 'SKILL.md').write_text('Follow the fixture task and check its result.')
        (self.repo / 'check.py').write_text('from pathlib import Path\nfiles=list(Path(".").glob("*.txt"))\nassert files\nfor p in files: assert p.read_text().strip() in ("alpha-v1","alpha-v2","beta-v1")\n')
        self.git('add','.')
        self.git('commit','-m','Fixture project')
        self.git('push', str(self.root / 'remote.git'), 'main')
        self.store = Store()
        self.addCleanup(self.store.close)
        self.project = engine.project(self.store, self.repo)
        self.lead = self.store.one("SELECT * FROM chats WHERE role='lead'")
        (self.store.root / 'checks.json').write_text(json.dumps({self.project['id']: [sys.executable, 'check.py']}))

    def tearDown(self):
        # Runners own files in the disposable directory; let them finish before cleanup.
        deadline = time.monotonic() + 20
        while self.live_runners() and time.monotonic() < deadline:
            time.sleep(.02)

    def live_runners(self):
        for run in self.store.rows('SELECT pid FROM runs WHERE pid IS NOT NULL'):
            try:
                os.kill(run['pid'], 0)
                return True
            except ProcessLookupError:
                pass
        return False

    def git(self, *args, cwd=None):
        return subprocess.check_output([self.real_git, *args], cwd=cwd or self.repo, stderr=subprocess.DEVNULL).decode().strip()

    def wait_delivery(self, count, feature_count=2):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            features = self.store.rows('SELECT * FROM features ORDER BY title')
            members = self.store.rows('SELECT id FROM tasks WHERE feature IS NOT NULL')
            if len(features)==feature_count and len(members)==count and all(item['status']=='pr_open' for item in features) and not self.live_runners():
                return features
            time.sleep(.03)
        self.fail('Delivery stalled: ' + json.dumps({'features': self.store.rows('SELECT * FROM features'),
            'tasks': self.store.tasks(), 'inbox': self.store.rows('SELECT * FROM inbox'),
            'errors': self.store.rows("SELECT text FROM messages WHERE role='error'")}))

    def test_malformed_review_recovers_and_publishes_without_a_code_repair(self):
        os.environ['DELIVERY_MALFORMED_REVIEW'] = '1'
        commands.execute(self.store, self.lead['id'], 'Add a search box to the dashboard')
        feature, = self.wait_delivery(2, feature_count=1)
        retries = self.store.rows("SELECT * FROM workflow_retries WHERE key LIKE 'review:%'")
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0]['status'], 'done')
        self.assertEqual(retries[0]['attempts'], 1)
        self.assertTrue(all(task['repair_attempts'] == 0 for task in self.store.tasks()))
        prs = json.loads((self.root / 'prs.json').read_text())
        self.assertEqual(len(prs), 1)
        self.assertFalse(prs[0]['isDraft'])
        self.assertIn('configured feature check and independent review passed', prs[0]['body'])

    def test_transient_worker_failure_resumes_and_publishes_unattended(self):
        os.environ['DELIVERY_NETWORK_ONCE'] = '1'
        commands.execute(self.store, self.lead['id'], 'Add a search box to the dashboard')
        feature, = self.wait_delivery(2, feature_count=1)
        retries = self.store.rows("SELECT * FROM workflow_retries WHERE key LIKE 'run:%'")
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0]['status'], 'done')
        self.assertTrue(all(task['repair_attempts'] == 0 for task in self.store.tasks()))

    def test_two_features_publish_separate_prs_and_followup_reuses_existing_pr(self):
        commands.execute(self.store, self.lead['id'], 'Build alpha and beta as separate features')
        first = self.wait_delivery(2)
        self.assertEqual([item['title'] for item in first], ['Alpha','Beta'])
        self.assertEqual(len({item['pr'] for item in first}), 2)
        self.assertEqual(len(json.loads((self.root / 'prs.json').read_text())), 2)
        alpha, beta = first
        old_pr = alpha['pr']
        os.environ['DELIVERY_ALPHA'] = alpha['id']
        commands.execute(self.store, self.lead['id'], 'Extend alpha to v2')
        final = self.wait_delivery(3)
        self.assertEqual(final[0]['id'], alpha['id'])
        self.assertEqual(final[0]['pr'], old_pr)
        self.assertEqual(final[1]['pr'], beta['pr'])
        self.assertEqual(len(json.loads((self.root / 'prs.json').read_text())), 2)
        self.assertEqual(self.git('--git-dir', str(self.root / 'remote.git'), 'show', final[0]['branch']+':alpha.txt').strip(), 'alpha-v2')
        self.assertEqual(self.git('--git-dir', str(self.root / 'remote.git'), 'show', final[1]['branch']+':beta.txt').strip(), 'beta-v1')
        self.assertFalse((self.repo / 'alpha.txt').exists())
        self.assertFalse((self.repo / 'beta.txt').exists())
        self.assertEqual(self.store.rows("SELECT * FROM tasks WHERE status!='verified'"), [])
        self.assertEqual(len(self.store.rows('SELECT * FROM checks')), 6)
        self.assertEqual(len(self.store.rows('SELECT * FROM reviews')), 6)

    def proposed_split(self):
        commands.execute(self.store, self.lead['id'], 'Add search to my dashboard')
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            decisions = self.store.rows("SELECT * FROM inbox WHERE category='decision' AND closed IS NULL")
            if decisions:
                break
            time.sleep(.03)
        self.assertEqual(len(decisions), 1)
        self.assertIn('Alpha', decisions[0]['question'])
        self.assertIn('Beta', decisions[0]['question'])
        self.assertEqual(self.store.tasks(), [])
        self.assertEqual(self.store.rows("SELECT * FROM features"), [])
        return decisions[0]['id']

    def test_proposed_split_waits_and_approval_publishes_the_shown_features(self):
        number = self.proposed_split()
        commands.execute(self.store, self.lead['id'], f'/answer {number} 2')
        self.assertEqual([item['title'] for item in self.wait_delivery(2)], ['Alpha', 'Beta'])
        with self.assertRaises(ValueError):
            commands.execute(self.store, self.lead['id'], f'/answer {number} 2')
        self.assertEqual(len(self.store.rows("SELECT * FROM features")), 2)

    def test_keeping_one_feature_replans_and_delivers_one_pr(self):
        number = self.proposed_split()
        commands.execute(self.store, self.lead['id'], f'/answer {number} 1')
        feature, = self.wait_delivery(2, feature_count=1)
        self.assertEqual(feature['title'], 'Dashboard search')
        self.assertEqual(len(json.loads((self.root / 'prs.json').read_text())), 1)

    def test_one_outcome_can_start_both_workers_without_a_decision(self):
        commands.execute(self.store, self.lead['id'], 'Add a search box to the dashboard')
        feature, = self.wait_delivery(2, feature_count=1)
        planner = self.store.one("SELECT started FROM runs WHERE chat=? AND kind='autoplan'", (self.lead['id'],))
        self.assertLessEqual(planner['started'], feature['created'])
        workers = self.store.rows("SELECT t.created,r.started FROM tasks t JOIN runs r ON r.chat=t.chat WHERE t.feature=?",
                                  (feature['id'],))
        self.assertEqual(len(workers), 2)
        for worker in workers:
            self.assertLessEqual(feature['created'], worker['created'])
            self.assertLessEqual(worker['created'], worker['started'])
        self.assertEqual(self.store.rows("SELECT * FROM feature_split_decisions"), [])

    def test_failed_combined_review_repairs_then_publishes_without_manual_commands(self):
        os.environ['DELIVERY_FAIL_COMBINED'] = '1'
        commands.execute(self.store, self.lead['id'], 'Build alpha and beta as separate features')
        delivered = self.wait_delivery(2)
        alpha = delivered[0]
        integration = self.store.task(alpha['integration_task'])
        self.assertEqual(integration['repair_attempts'], 1)
        self.assertEqual(integration['status'], 'verified')
        self.assertEqual(self.git('--git-dir', str(self.root / 'remote.git'), 'show', alpha['branch']+':alpha.txt').strip(), 'alpha-v2')
        self.assertEqual([review['verdict'] for review in self.store.rows(
            'SELECT verdict FROM reviews WHERE task=? ORDER BY id', (integration['id'],))], ['fail','pass'])


if __name__ == '__main__':
    unittest.main()
