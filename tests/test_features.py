"""Feature integration uses temporary Git repos and fake GitHub/QA responses."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_orchestrator import cli, engine, features
from agent_orchestrator.store import Store, dumps


class Features(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='overseer-feature-test-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-b', 'main')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        self.collection = self.root / 'collection'
        env = patch.dict(os.environ, {'AGENT_ORCHESTRATOR_SKILLS_ROOT': str(self.collection),
                                      'HOME': str(self.root / 'home'), 'CODEX_HOME': str(self.root / 'codex')})
        env.start()
        self.addCleanup(env.stop)
        skill = self.collection / '.agents/skills/qa'
        skill.mkdir(parents=True)
        (skill / 'SKILL.md').write_text('Review changes independently.')
        (self.repo / 'shared.txt').write_text('base\n')
        self.git('add', '.')
        self.git('commit', '-m', 'Initial')
        self.base = self.git('rev-parse', 'HEAD')
        self.store = Store(self.root / 'state')
        self.addCleanup(self.store.close)
        self.project = engine.project(self.store, self.repo)
        self.lead = self.store.one("SELECT * FROM chats WHERE role='lead'")
        self.check = [sys.executable, '-c', 'from pathlib import Path; assert Path("frontend.txt").exists() and Path("backend.txt").exists()']
        (self.store.root / 'checks.json').write_text(dumps({self.project['id']: self.check}))
        self.create_feature('f-test')
        self.repairs = patch('agent_orchestrator.lead_actions.after_check_failure', side_effect=self.repair)
        self.repair_mock = self.repairs.start()
        self.addCleanup(self.repairs.stop)

    def git(self, *args, cwd=None):
        return engine.git(cwd or self.repo, *args)

    def create_feature(self, identifier, status='building', depends_on=None):
        self.store.write('''INSERT INTO features
            (id,project,title,prompt,base,target_branch,branch,review_skill,check_command,status,depends_on,created,updated)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''', (identifier, self.project['id'], 'Complete search',
                'Frontend and backend work together.', self.base, 'main', 'orchestrator/' + identifier,
                'qa', dumps(self.check), status, depends_on, time.time(), time.time()))

    def worker(self, name, path=None, content=None):
        task = engine.add_task(self.store, self.project['id'], name, 'qa')
        cwd = self.root / name
        branch = 'orchestrator/' + task
        self.git('worktree', 'add', '-b', branch, str(cwd), self.base)
        (cwd / (path or name + '.txt')).write_text(content or name)
        self.git('add', '.', cwd=cwd)
        self.git('commit', '-m', name, cwd=cwd)
        chat = 'chat-' + name
        now = time.time()
        skill = str(self.collection / '.agents/skills/qa/SKILL.md')
        self.store.write('''INSERT INTO chats
            (id,project,parent,name,role,skill,skill_path,cwd,branch,status,created,updated)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''', (chat, self.project['id'], self.lead['id'], name,
                'worker', 'qa', skill, str(cwd), branch, 'finished', now, now))
        self.store.write("UPDATE tasks SET feature='f-test',chat=?,branch=?,base=?,status='needs_review' WHERE id=?",
                         (chat, branch, self.base, task))
        engine.verify(self.store, task, [sys.executable, '-c', 'pass'])
        self.review(self.store, task, 'qa')
        self.assertTrue(engine.certify(self.store, task))
        return task, cwd

    def review(self, store, task_id, skill):
        task = store.task(task_id)
        head, fingerprint = engine.fingerprint(store.chat(task['chat'])['cwd'])
        store.write('''INSERT INTO reviews(task,chat,verdict,revision,fingerprint,ts)
            VALUES(?,?,?,?,?,?)''', (task_id, self.lead['id'], 'pass', head, fingerprint, time.time()))
        return 'fake-review-run'

    def repair(self, store, task_id, findings, integration_locked=False):
        item = store.one('SELECT * FROM features WHERE integration_task=?', (task_id,))
        features.block(store, item, '; '.join(findings))

    def integrate(self):
        with patch.object(engine, 'review', side_effect=self.review):
            features.advance(self.store, 'f-test')
        return features.feature(self.store, 'f-test')

    def test_exhausted_early_draft_retry_is_not_restarted_by_the_lifecycle_pump(self):
        self.worker('frontend')
        self.store.write("UPDATE tasks SET status='needs_review' WHERE feature='f-test'")
        item = features.feature(self.store, 'f-test')
        key = 'draft:f-test:' + dumps(features.draft_revisions(self.store, item))
        self.store.write("""INSERT INTO workflow_retries(key,chat,kind,prompt,next_at,status,attempts)
            VALUES(?,?,'draft:f-test','',0,'exhausted',3)""", (key, self.lead['id']))
        with patch.object(features, 'github_repo', return_value='test/repo'), patch.object(features, 'integrate') as integrate:
            features.advance(self.store, 'f-test')
        integrate.assert_not_called()

    def test_final_integration_fetches_and_includes_current_target_branch(self):
        self.worker('frontend')
        self.worker('backend')
        remote = self.root / 'remote.git'
        subprocess.run(['git', 'init', '--bare', str(remote)], check=True, capture_output=True)
        self.git('remote', 'add', 'origin', 'https://github.com/test/repo.git')
        (self.repo / 'main-only.txt').write_text('landed after dispatch')
        self.git('add', 'main-only.txt')
        self.git('commit', '-m', 'Advance main')
        latest = self.git('rev-parse', 'HEAD')
        self.git('push', str(remote), 'main')
        original_git = engine.git
        def git(cwd, *args):
            if args[0] == 'fetch':
                args = (args[0], str(remote), *args[2:])
            return original_git(cwd, *args)
        with patch.object(engine, 'git', side_effect=git):
            item = self.integrate()
        integration = self.store.task(item['integration_task'])
        cwd = Path(self.store.chat(integration['chat'])['cwd'])
        self.assertEqual((cwd / 'main-only.txt').read_text(), 'landed after dispatch')
        self.git('merge-base', '--is-ancestor', latest, 'HEAD', cwd=cwd)
        self.assertTrue(engine.certify(self.store, integration['id']))

    def test_target_fetch_failure_uses_infrastructure_retry_without_code_repairs(self):
        self.worker('frontend')
        self.worker('backend')
        original_git = engine.git
        def git(cwd, *args):
            if args[0] == 'fetch':
                raise ValueError('Network connection reset')
            return original_git(cwd, *args)
        with patch.object(features, 'github_repo', return_value='test/repo'), \
                patch.object(engine, 'git', side_effect=git):
            features.advance(self.store, 'f-test')
        item = features.feature(self.store, 'f-test')
        self.assertEqual(item['status'], 'blocked')
        self.repair_mock.assert_not_called()
        self.assertTrue(self.store.one('SELECT kind FROM workflow_retries')['kind'].startswith('integrate:'))
        self.assertEqual(self.store.task(item['integration_task'])['repair_attempts'], 0)

    def test_later_overlapping_task_inherits_the_verified_predecessor(self):
        first, cwd = self.worker('frontend', path='shared.txt', content='first change')
        self.store.write('UPDATE tasks SET expected_files=? WHERE id=?', (dumps(['shared.txt']), first))
        second = engine.add_task(self.store, self.project['id'], 'Second change', 'qa')
        self.store.write("UPDATE tasks SET feature='f-test',base=?,expected_files=? WHERE id=?",
                         (self.base, dumps(['shared.txt']), second))
        with patch.object(engine, 'start', return_value='fake-run'):
            chat = engine.dispatch(self.store, second)
        next_cwd = Path(self.store.chat(chat)['cwd'])
        self.assertEqual((next_cwd / 'shared.txt').read_text(), 'first change')
        next_base = self.git('rev-parse', 'HEAD', cwd=next_cwd)
        self.assertEqual(self.store.task(second)['base'], next_base)
        self.git('merge-base', '--is-ancestor', self.git('rev-parse', 'HEAD', cwd=cwd), next_base)

    def test_draft_merge_refuses_an_active_integration_worker_or_check(self):
        self.worker('frontend')
        self.worker('backend')
        item = self.integrate()
        integration = self.store.task(item['integration_task'])
        self.store.write("UPDATE chats SET status='running' WHERE id=?", (integration['chat'],))
        with self.assertRaisesRegex(ValueError, 'active integration'):
            features.integrate(self.store, item, draft=True)
        self.store.write("UPDATE chats SET status='finished' WHERE id=?", (integration['chat'],))
        self.store.write("INSERT INTO active_checks(id,chat,pid) VALUES('k',?,1)", (integration['chat'],))
        with self.assertRaisesRegex(ValueError, 'active integration'):
            features.integrate(self.store, item, draft=True)

    def test_followup_to_early_draft_uses_its_committed_integration(self):
        from agent_orchestrator import planning
        self.worker('frontend')
        self.worker('backend')
        item = self.integrate()
        self.store.write('DELETE FROM reviews WHERE task=?', (item['integration_task'],))
        self.store.write("UPDATE features SET status='building',pr='https://github.com/test/repo/pull/1' WHERE id=?", (item['id'],))
        integration = self.store.task(item['integration_task'])
        expected = self.git('rev-parse', 'HEAD', cwd=self.store.chat(integration['chat'])['cwd'])
        planning.record(self.store, self.lead, {'features': [{'id': item['id'], 'tasks': [
            {'title': 'Follow-up', 'prompt': 'Extend it', 'skill': 'qa'}]}]}, '')
        followup = self.store.one("SELECT base FROM tasks WHERE title='Follow-up'")
        self.assertEqual(followup['base'], expected)

    def test_early_draft_never_certifies_and_promotes_same_pr_after_verification(self):
        first, _ = self.worker('frontend')
        second, _ = self.worker('backend')
        self.store.write("UPDATE tasks SET status='needs_review' WHERE feature='f-test'")
        original_git = engine.git
        url = 'https://github.com/test/repo/pull/9'
        def git(cwd, *args):
            return '' if args[0] == 'push' else original_git(cwd, *args)
        with patch.object(features, 'github_repo', return_value='test/repo'), \
                patch.object(engine, 'git', side_effect=git), \
                patch.object(features, 'gh', side_effect=['[]', url]) as gh:
            features.advance(self.store, 'f-test')
        draft = features.feature(self.store, 'f-test')
        self.assertEqual(draft['status'], 'building')
        self.assertEqual(draft['pr'], url)
        self.assertIn('--draft', gh.call_args.args)
        self.assertFalse(engine.certify(self.store, draft['integration_task']))
        self.assertTrue(engine.certify(self.store, first))
        self.assertTrue(engine.certify(self.store, second))
        engine.verify(self.store, draft['integration_task'], self.check)
        self.review(self.store, draft['integration_task'], 'qa')
        existing = dict(url=url, state='OPEN', headRefName=draft['branch'], baseRefName='main',
                        isCrossRepository=False, isDraft=True)
        with patch.object(features, 'github_repo', return_value='test/repo'), \
                patch.object(engine, 'git', side_effect=git), \
                patch.object(features, 'gh', side_effect=[json.dumps([existing]), '']) as gh:
            features.publish(self.store, draft)
        self.assertEqual(gh.call_args.args[1:], ('pr', 'ready', url))
        self.assertEqual(features.feature(self.store, 'f-test')['status'], 'pr_open')
        self.assertEqual(features.feature(self.store, 'f-test')['pr'], url)

    def test_combines_workers_before_check_review_and_one_pr(self):
        self.worker('frontend')
        self.worker('backend')
        item = self.integrate()
        self.assertEqual(item['status'], 'reviewing')
        integration = self.store.task(item['integration_task'])
        self.assertIsNone(integration['feature'])
        cwd = Path(self.store.chat(integration['chat'])['cwd'])
        self.assertTrue((cwd / 'frontend.txt').exists())
        self.assertTrue((cwd / 'backend.txt').exists())
        original_git, pushes = engine.git, []

        def git(cwd, *args):
            if args[0] == 'push':
                pushes.append(args)
                return ''
            return original_git(cwd, *args)

        with patch.object(features, 'github_repo', return_value='test/repo'), \
                patch.object(features, 'gh', side_effect=['[]', 'https://github.com/test/repo/pull/1']) as gh, \
                patch.object(engine, 'git', side_effect=git):
            features.advance(self.store, 'f-test')
            features.advance(self.store, 'f-test')
        self.assertEqual(gh.call_count, 2)
        self.assertEqual(len(pushes), 1)
        self.assertNotIn('--force', pushes[0])
        self.assertEqual(features.feature(self.store, 'f-test')['status'], 'pr_open')

    def test_existing_pr_is_reused_after_publication_retry(self):
        self.worker('frontend')
        self.worker('backend')
        self.integrate()
        original_git = engine.git
        with patch.object(features, 'github_repo', return_value='test/repo'), \
                patch.object(features, 'gh', return_value='[{"state":"OPEN","url":"https://github.com/test/repo/pull/2","headRefName":"orchestrator/f-test","baseRefName":"main","isCrossRepository":false}]') as gh, \
                patch.object(engine, 'git', side_effect=lambda cwd, *args: '' if args[0] == 'push' else original_git(cwd, *args)):
            features.advance(self.store, 'f-test')
        self.assertEqual(gh.call_count, 1)
        self.assertTrue(features.feature(self.store, 'f-test')['pr'].endswith('/2'))

    def test_followup_requires_the_recorded_open_pr_before_push(self):
        self.worker('frontend')
        self.worker('backend')
        item = self.integrate()
        recorded = 'https://github.com/Test/Repo/pull/7#discussion'
        self.store.write("UPDATE features SET pr=? WHERE id=?", (recorded, item['id']))
        other = dict(url='https://github.com/test/repo/pull/8', state='OPEN', headRefName=item['branch'],
                     baseRefName=item['target_branch'], isCrossRepository=False)
        original_git = engine.git

        def git(cwd, *args):
            self.assertNotEqual(args[0], 'push', 'Follow-up attempted to push without its recorded PR')
            return original_git(cwd, *args)

        with patch.object(features, 'github_repo', return_value='test/repo'), patch.object(engine, 'git', side_effect=git):
            for result in ([other], []):
                with self.subTest(result=result), patch.object(features, 'gh', return_value=dumps(result)) as gh:
                    with self.assertRaisesRegex(ValueError, 'recorded PR'):
                        features.publish(self.store, item)
                    gh.assert_called_once()
                    self.assertEqual(features.feature(self.store, item['id'])['pr'], recorded)

    def test_merge_confirmed_during_followup_publication_is_preserved(self):
        self.worker('frontend')
        self.worker('backend')
        item = self.integrate()
        url = 'https://github.com/test/repo/pull/7'
        self.store.write("UPDATE features SET pr=? WHERE id=?", (url + '#issuecomment-123', item['id']))
        original_git = engine.git

        def git(cwd, *args):
            if args[0] == 'push':
                features.refresh_pr(self.store, url)
                return ''
            return original_git(cwd, *args)
        listed = dict(url=url, state='OPEN', headRefName=item['branch'], baseRefName=item['target_branch'],
                      isCrossRepository=False)
        with patch.object(features, 'github_repo', return_value='test/repo'), patch.object(engine, 'git', side_effect=git), \
                patch.object(features, 'gh', side_effect=[dumps([listed]), dumps({'state': 'MERGED', 'mergeCommit': {'oid': self.base}})]):
            features.advance(self.store, item['id'])
        self.assertEqual(features.feature(self.store, item['id'])['status'], 'merged')
        self.assertEqual(self.store.one("SELECT state FROM pull_requests WHERE url=?", (url,))['state'], 'MERGED')

    def test_dirty_worker_and_stale_evidence_cannot_publish(self):
        _, cwd = self.worker('frontend')
        self.worker('backend')
        self.integrate()
        (cwd / 'frontend.txt').write_text('changed after review')
        with patch.object(features, 'gh') as gh:
            features.advance(self.store, 'f-test')
        gh.assert_not_called()
        self.assertEqual(features.feature(self.store, 'f-test')['status'], 'blocked')

    def test_publication_waits_for_any_member_run(self):
        task, _ = self.worker('frontend')
        self.worker('backend')
        self.integrate()
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES(?,?,?,?,?,?)",
                         ('active-member', self.store.task(task)['chat'], 'Inspect', 'chat', 'running', time.time()))
        with patch.object(features, 'gh') as gh:
            features.advance(self.store, 'f-test')
        gh.assert_not_called()
        self.assertEqual(features.feature(self.store, 'f-test')['status'], 'reviewing')

    def test_conflict_retained_then_retry_checks_combined_resolution(self):
        self.worker('frontend', 'shared.txt', 'front\n')
        self.worker('backend', 'shared.txt', 'back\n')
        item = self.integrate()
        self.assertEqual(item['status'], 'blocked')
        cwd = self.store.root / 'worktrees/f-test'
        self.assertIn('UU shared.txt', self.git('status', '--porcelain', cwd=cwd))
        (cwd / 'shared.txt').write_text('both\n')
        (cwd / 'frontend.txt').write_text('front')
        (cwd / 'backend.txt').write_text('back')
        self.git('add', '.', cwd=cwd)
        self.git('commit', '-m', 'Resolve feature integration', cwd=cwd)
        with patch.object(engine, 'review', side_effect=self.review):
            features.retry(self.store, 'f-test')
        self.assertEqual(features.feature(self.store, 'f-test')['status'], 'reviewing')

    def test_failed_combined_check_does_not_review_or_publish(self):
        self.worker('frontend')
        self.worker('backend')
        self.store.write("UPDATE features SET check_command=? WHERE id='f-test'",
                         (dumps([sys.executable, '-c', 'raise SystemExit(1)']),))
        with patch.object(engine, 'review') as review, patch.object(features, 'gh') as gh:
            features.advance(self.store, 'f-test')
        review.assert_not_called()
        gh.assert_not_called()
        self.assertEqual(features.feature(self.store, 'f-test')['status'], 'blocked')

    def test_reopening_pr_allows_retry_of_failed_followup_check(self):
        self.worker('frontend')
        self.worker('backend')
        url = 'https://github.com/test/repo/pull/7'
        self.store.write("UPDATE features SET pr=?,check_command=? WHERE id='f-test'",
                         (url, dumps([sys.executable, '-c', 'raise SystemExit(1)'])))
        failed = self.integrate()
        self.assertEqual(failed['status'], 'blocked')
        with patch.object(features, 'gh', side_effect=['{"state":"CLOSED"}', '{"state":"OPEN"}']):
            features.refresh_pr(self.store, url)
            self.assertEqual(features.retry(self.store, 'f-test'), url)
            self.store.write("UPDATE pull_requests SET attempted=0 WHERE url=?", (url,))
            features.refresh_pr(self.store, url)
        reopened = features.feature(self.store, 'f-test')
        self.assertEqual((reopened['status'], reopened['error']), ('blocked', failed['error']))
        with patch.object(engine, 'review', side_effect=self.review) as review:
            features.retry(self.store, 'f-test')
        task = failed['integration_task']
        checks = self.store.rows("SELECT exit_code FROM checks WHERE task=? ORDER BY id", (task,))
        self.assertEqual([check['exit_code'] for check in checks], [1, 0])
        review.assert_called_once_with(self.store, task, 'qa')

    def test_integration_repair_finishing_after_merge_reconciles_feature(self):
        from agent_orchestrator.lead_actions import after_worker

        self.worker('frontend')
        self.worker('backend')
        task = self.integrate()['integration_task']
        url = 'https://github.com/test/repo/pull/7'
        self.store.write("UPDATE features SET pr=?,status='repairing' WHERE id='f-test'", (url,))
        self.store.write("""INSERT INTO runs(id,chat,prompt,kind,status,started)
            VALUES('repair',?,'Repair integration','chat','running',?)""",
                         (self.store.task(task)['chat'], time.time()))
        with patch.object(features, 'gh', return_value=dumps({'state': 'MERGED', 'mergeCommit': {'oid': self.base}})):
            features.refresh_pr(self.store, url)
        self.assertEqual(features.retry(self.store, 'f-test'), url)
        self.assertEqual(features.feature(self.store, 'f-test')['status'], 'repairing')
        self.store.write("UPDATE runs SET status='finished' WHERE id='repair'")
        with patch.object(engine, 'verify') as verify, patch.object(engine, 'review') as review:
            after_worker(self.store, task)
        self.assertEqual(features.feature(self.store, 'f-test')['status'], 'merged')
        verify.assert_not_called()
        review.assert_not_called()

    def test_pr_closes_while_followup_integration_check_is_running(self):
        from concurrent.futures import ThreadPoolExecutor
        from agent_orchestrator.textual_ui import read_state

        self.repairs.stop()
        self.worker('frontend')
        self.worker('backend')
        item = self.integrate()
        chat = self.store.task(item['integration_task'])['chat']
        url = 'https://github.com/test/repo/pull/7'
        started, release = self.root / 'started', self.root / 'release'
        check = [sys.executable, '-c', """
import sys, time
from pathlib import Path
Path(sys.argv[1]).touch()
deadline = time.monotonic() + 10
while not Path(sys.argv[2]).exists() and time.monotonic() < deadline:
    time.sleep(.01)
print('follow-up check failed')
sys.exit(1)
""", str(started), str(release)]
        self.store.write("UPDATE features SET status='building',pr=?,check_command=? WHERE id=?",
                         (url, dumps(check), item['id']))

        def integrate():
            worker_store = Store(self.store.root)
            try:
                features.advance(worker_store, item['id'])
            finally:
                worker_store.close()

        with ThreadPoolExecutor(1) as pool, patch.object(engine, 'start') as start:
            result = pool.submit(integrate)
            try:
                deadline = time.monotonic() + 5
                while not started.exists() and not result.done() and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertTrue(started.exists())
                with patch.object(features, 'gh', return_value='{"state":"CLOSED"}'):
                    features.refresh_pr(self.store, url)
                self.assertEqual(features.feature(self.store, item['id'])['status'], 'integrating')
                self.assertEqual(read_state(self.store.root, chat, {})['selected'], chat)
            finally:
                release.touch()
            result.result(timeout=5)
            start.assert_not_called()
        finished = features.feature(self.store, item['id'])
        self.assertEqual(finished['status'], 'closed')
        self.assertIn('Combined feature check failed', finished['error'])
        self.assertEqual(read_state(self.store.root, chat, {})['selected'], self.lead['id'])
        self.assertEqual(self.store.one("SELECT exit_code FROM checks WHERE task=? ORDER BY id DESC LIMIT 1",
                                        (item['integration_task'],))['exit_code'], 1)

    def test_merged_pr_suppresses_conflict_repair_and_retains_findings(self):
        self.repairs.stop()
        self.worker('frontend', 'shared.txt', 'front')
        self.worker('backend', 'shared.txt', 'back')
        url = 'https://github.com/test/repo/pull/7'
        self.store.write("UPDATE features SET pr=? WHERE id='f-test'", (url,))
        with patch.object(features, 'gh', return_value=dumps({'state': 'MERGED', 'mergeCommit': {'oid': self.base}})):
            features.refresh_pr(self.store, url)
        with patch.object(engine, 'start') as start:
            item = self.integrate()
        start.assert_not_called()
        self.assertEqual(item['status'], 'merged')
        self.assertIn('Merge conflicts in:\nshared.txt', item['error'])
        self.assertIn('UU shared.txt', self.git('status', '--porcelain', cwd=self.store.root / 'worktrees/f-test'))

    def test_retry_of_blocked_feature_with_closed_pr_starts_no_work(self):
        self.worker('frontend')
        url = 'https://github.com/test/repo/pull/7'
        self.store.write("UPDATE features SET status='publishing',pr=? WHERE id='f-test'", (url,))
        with patch.object(features, 'gh', return_value='{"state":"CLOSED"}'):
            features.refresh_pr(self.store, url)
        features.block(self.store, features.feature(self.store, 'f-test'), 'publication failed')
        self.assertEqual(features.feature(self.store, 'f-test')['status'], 'closed')
        # A previous publication may already have left the two ledger records out of sync.
        self.store.write("UPDATE features SET status='blocked' WHERE id='f-test'")
        with patch.object(engine, 'verify') as verify, patch.object(engine, 'review') as review, \
                patch.object(engine, 'pump') as pump:
            self.assertEqual(features.retry(self.store, 'f-test'), url)
            verify.assert_not_called()
            review.assert_not_called()
            pump.assert_not_called()
        item = features.feature(self.store, 'f-test')
        self.assertEqual((item['status'], item['error']), ('closed', 'publication failed'))

    def test_interrupted_and_overlapping_checks_release_only_their_own_marker(self):
        chat = self.lead['id']
        with self.store.checking(chat):
            with self.assertRaises(OSError), self.store.checking(chat):
                self.assertEqual(len(self.store.rows("SELECT id FROM active_checks")), 2)
                raise OSError('check failed to start')
            subprocess.run([sys.executable, '-c', """
import os, sys
from pathlib import Path
from agent_orchestrator.store import Store
with Store(Path(sys.argv[1])).checking(sys.argv[2]):
    os._exit(0)
""", str(self.store.root), chat], check=True)
            # Simulate the dead owner's PID having been assigned to this still-live process.
            self.store.write("UPDATE active_checks SET pid=?", (os.getpid(),))
            self.assertEqual(len(self.store.rows("SELECT id FROM active_checks")), 2)
            self.store.clear_interrupted_checks()
            self.assertEqual(self.store.rows("SELECT pid FROM active_checks"), [{'pid': os.getpid()}])
        self.assertEqual(self.store.rows("SELECT id FROM active_checks"), [])

    def test_restart_and_retry_reconcile_only_abandoned_feature_operations(self):
        from agent_orchestrator.textual_ui import read_state

        self.worker('frontend')
        self.worker('backend')
        item = self.integrate()
        chat = self.store.task(item['integration_task'])['chat']
        url = 'https://github.com/test/repo/pull/9'
        live_task, _ = self.worker('followup')
        live_chat = self.store.task(live_task)['chat']
        self.create_feature('f-live', status='integrating')
        self.store.write("UPDATE tasks SET feature=NULL WHERE id=?", (live_task,))
        self.store.write("UPDATE features SET pr=?,status='publishing' WHERE id='f-test'", (url,))
        self.store.write("UPDATE features SET pr=?,integration_task=? WHERE id='f-live'", (url, live_task))
        self.create_feature('f-unknown', status='integrating')
        with patch.object(features, 'gh', return_value=dumps({'state': 'MERGED', 'mergeCommit': {'oid': self.base}})):
            features.refresh_pr(self.store, url)

        self.store.close()
        self.store = Store(self.root / 'state')
        self.addCleanup(self.store.close)
        with features.locked(self.store, 'f-live') as acquired, features.monitor_prs(self.store.root):
            self.assertTrue(acquired)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if (features.feature(self.store, 'f-test')['status'] == 'merged' and
                        features.feature(self.store, 'f-unknown')['status'] == 'blocked'):
                    break
                time.sleep(.01)
            self.assertEqual(features.feature(self.store, 'f-unknown')['status'], 'blocked')
            self.assertEqual(features.feature(self.store, 'f-test')['status'], 'merged')
            self.assertEqual(features.feature(self.store, 'f-live')['status'], 'integrating')
            visible = {c['id'] for c in read_state(self.store.root, live_chat, {})['chats']}
            self.assertIn(live_chat, visible)
            self.assertNotIn(chat, visible)
            with self.assertRaisesRegex(ValueError, 'already running'):
                features.retry(self.store, 'f-live')
        self.assertEqual(features.retry(self.store, 'f-live'), url)
        self.assertEqual(features.feature(self.store, 'f-live')['status'], 'merged')
        self.assertEqual(read_state(self.store.root, live_chat, {})['selected'], self.lead['id'])

    def test_retry_cannot_race_active_feature(self):
        with features.locked(self.store, 'f-test'):
            with self.assertRaisesRegex(ValueError, 'already running'):
                features.retry(self.store, 'f-test')

    def test_recovers_existing_feature_branch_before_worktree_creation(self):
        self.worker('frontend')
        self.worker('backend')
        self.git('branch', 'orchestrator/f-test', self.base)
        self.assertEqual(self.integrate()['status'], 'reviewing')

    def test_different_push_repository_is_rejected(self):
        self.git('remote', 'add', 'origin', 'https://github.com/test/repo.git')
        self.assertEqual(features.github_repo(self.repo), 'test/repo')
        self.git('remote', 'set-url', '--push', 'origin', 'https://github.com/other/repo.git')
        with self.assertRaisesRegex(ValueError, 'origin remote'):
            features.github_repo(self.repo)

    def test_wrong_existing_pr_is_rejected_before_push(self):
        self.worker('frontend')
        self.worker('backend')
        self.integrate()
        original_git, pushes = engine.git, []

        def git(cwd, *args):
            if args[0] == 'push':
                pushes.append(args)
                return ''
            return original_git(cwd, *args)

        response = [{'state': 'OPEN', 'url': 'https://github.com/other/repo/pull/1',
                     'headRefName': 'orchestrator/f-test', 'baseRefName': 'main', 'isCrossRepository': False}]
        with patch.object(features, 'github_repo', return_value='test/repo'), \
                patch.object(features, 'gh', return_value=dumps(response)), \
                patch.object(engine, 'git', side_effect=git):
            features.advance(self.store, 'f-test')
        self.assertFalse(pushes)
        self.assertEqual(features.feature(self.store, 'f-test')['status'], 'blocked')

    def test_dependency_waits_for_real_merged_commit_on_target(self):
        self.store.write("UPDATE features SET pr='https://github.com/test/repo/pull/1' WHERE id='f-test'")
        self.create_feature('f-dependent', status='waiting', depends_on='f-test')
        waiting_task = engine.add_task(self.store, self.project['id'], 'Dependent work', 'qa')
        self.store.write("UPDATE tasks SET feature='f-dependent',base=? WHERE id=?", (self.base, waiting_task))
        bare = self.root / 'origin.git'
        subprocess.run(['git', 'init', '--bare', str(bare)], check=True, capture_output=True)
        self.git('remote', 'add', 'origin', str(bare))
        (self.repo / 'merged.txt').write_text('merged prerequisite')
        self.git('add', '.')
        self.git('commit', '-m', 'Merge prerequisite')
        merged = self.git('rev-parse', 'HEAD')
        self.git('push', 'origin', 'main')
        with patch.object(features, 'github_repo', return_value='test/repo'), \
                patch.object(features, 'gh', return_value=dumps({'state': 'OPEN'})):
            self.assertFalse(features.release_dependencies(self.store, 'f-dependent'))
        self.store.write("UPDATE pull_requests SET attempted=0")
        with patch.object(features, 'gh', return_value=dumps({'state': 'CLOSED'})) as lookup:
            self.assertFalse(features.release_dependencies(self.store, 'f-dependent'))
            self.assertFalse(features.release_dependencies(self.store, 'f-dependent'))
            self.assertEqual(lookup.call_count, 1)
        self.assertEqual(features.feature(self.store, 'f-dependent')['status'], 'waiting')
        self.store.write("UPDATE pull_requests SET attempted=0")
        with patch.object(features, 'github_repo', return_value='test/repo'), \
                patch.object(features, 'gh', return_value=dumps({'state': 'MERGED', 'mergeCommit': {'oid': merged}})):
            self.assertTrue(features.release_dependencies(self.store, 'f-dependent'))
        dependent = features.feature(self.store, 'f-dependent')
        self.assertEqual(dependent['base'], merged)
        self.assertEqual(dependent['status'], 'building')
        self.assertEqual(self.store.task(waiting_task)['base'], merged)
        self.assertEqual(self.store.task(waiting_task)['status'], 'planned')

    def test_idle_monitor_reconciles_published_pr_and_preserves_confirmation(self):
        url = 'https://github.com/test/repo/pull/9'
        self.store.write("UPDATE features SET pr=?,status='pr_open'", (url,))
        def wait_for_state(expected):
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if self.store.rows("SELECT state FROM pull_requests WHERE url=?", (url,)) == [{'state': expected}]:
                    return
                time.sleep(.01)
            self.fail(f'Idle PR monitor never recorded {expected}')

        with patch.object(features, 'PR_REFRESH_SECONDS', .1), patch.object(features, 'gh',
                side_effect=[dumps({'state': 'OPEN'}), dumps({'state': 'CLOSED'})]) as gh:
            with features.monitor_prs(self.store.root):
                wait_for_state('OPEN')
                wait_for_state('CLOSED')
            self.assertEqual(gh.call_count, 2)
            gh.assert_called_with(self.store.root, 'pr', 'view', url, '--json', 'state,mergeCommit')
        restarted = Store(self.store.root)
        self.addCleanup(restarted.close)
        self.assertEqual(features.feature(restarted, 'f-test')['status'], 'closed')
        with patch.object(features, 'gh', side_effect=ValueError('offline')) as failed:
            features.refresh_pr(restarted, url)
            failed.assert_not_called()
            restarted.write("UPDATE pull_requests SET attempted=0")
            with self.assertRaisesRegex(ValueError, 'offline'):
                features.refresh_pr(restarted, url)
            features.refresh_pr(restarted, url)
            failed.assert_called_once()
        self.assertEqual(restarted.one("SELECT state FROM pull_requests")['state'], 'CLOSED')

    def test_restart_consolidates_legacy_cached_pr_aliases(self):
        canonical = 'https://github.com/test/repo/pull/9'
        self.store.write("PRAGMA user_version=0")
        self.store.write("INSERT INTO pull_requests VALUES(?, 'CLOSED', NULL, 1)",
                         ('https://github.com/Test/Repo/pull/9',))
        self.store.write("INSERT INTO pull_requests VALUES(?, NULL, NULL, ?)", (canonical, time.time()))
        reopened = Store(self.store.root)
        self.addCleanup(reopened.close)
        with patch.object(features, 'gh', side_effect=AssertionError('alias bypassed throttle')):
            features.refresh_pr(reopened, canonical + '#issuecomment-123')
        self.assertEqual(reopened.rows("SELECT url,state FROM pull_requests"),
                         [{'url': canonical, 'state': 'CLOSED'}])

    def test_web_monitor_invalidates_edited_verified_worktree(self):
        task, cwd = self.worker('frontend')
        initial_check = threading.Event()
        revalidate = Store.revalidate_tasks

        def check(store):
            revalidate(store)
            initial_check.set()

        def dashboard(*args, **kwargs):
            self.assertTrue(initial_check.wait(4))
            self.assertEqual(self.store.task(task)['status'], 'verified')
            (cwd / 'frontend.txt').write_text('edited after passing review')
            until = time.monotonic() + 4
            while self.store.task(task)['status'] == 'verified' and time.monotonic() < until:
                time.sleep(.02)
            board = self.store.snapshot(verify=False)
            self.assertEqual(next(t['status'] for t in board['tasks'] if t['id'] == task), 'needs_review')

        with patch.dict(os.environ, {'AGENT_ORCHESTRATOR_HOME': str(self.store.root)}), \
                patch.object(Store, 'revalidate_tasks', check), patch.object(features, 'PR_REFRESH_SECONDS', .05), \
                patch.object(cli.web, 'serve', dashboard):
            self.assertEqual(cli.main(['web']), 0)

    def test_only_configured_argument_lists_are_checks(self):
        self.assertEqual(features.check_command(self.store, self.project['id']), self.check)
        (self.store.root / 'checks.json').write_text(dumps({self.project['id']: 'echo not a list'}))
        with self.assertRaisesRegex(ValueError, 'argument list'):
            features.check_command(self.store, self.project['id'])

    def test_rechecking_verified_evidence_cannot_prevent_invalidation(self):
        task, cwd = self.worker('frontend')
        original = self.store.task(task)
        valid = engine.fingerprint(cwd)
        fingerprint = engine.fingerprint

        def changed(directory):
            # Another reader finishes validating the old source during this check.
            with patch.object(engine, 'fingerprint', return_value=valid):
                self.assertTrue(engine.certify(self.store, task))
            self.assertEqual(self.store.task(task)['updated'], original['updated'])
            return fingerprint(directory)

        (Path(cwd) / 'frontend.txt').write_text('Changed after verification')
        with patch.object(engine, 'fingerprint', side_effect=changed):
            self.assertFalse(engine.certify(self.store, task))
        self.assertEqual(self.store.task(task)['status'], 'needs_review')

    def test_retry_fills_missing_member_checks_without_manual_verify(self):
        first, _ = self.worker('frontend')
        second, _ = self.worker('backend')
        self.store.write('DELETE FROM checks WHERE task IN (?,?)', (first, second))
        self.store.write('DELETE FROM reviews WHERE task IN (?,?)', (first, second))
        self.store.write("UPDATE tasks SET status='needs_review' WHERE feature='f-test'")
        (self.store.root / 'checks.json').write_text(dumps({self.project['id']: [sys.executable, '-c', 'pass']}))

        def review(store, task_id, skill):
            result = self.review(store, task_id, skill)
            engine.certify(store, task_id)
            return result

        with patch.object(engine, 'review', side_effect=review):
            features.retry(self.store, 'f-test')
        self.assertEqual(self.store.task(first)['status'], 'verified')
        self.assertEqual(self.store.task(second)['status'], 'verified')
        self.assertEqual(features.feature(self.store, 'f-test')['status'], 'reviewing')

    def test_retry_dispatches_queued_work_but_not_plan_only_tasks(self):
        task = engine.add_task(self.store, self.project['id'], 'Planned', 'qa')
        self.store.write("UPDATE tasks SET feature='f-test' WHERE id=?", (task,))
        with patch.object(engine, 'pump') as pump:
            features.retry(self.store, 'f-test')
            pump.assert_not_called()
            self.store.write("UPDATE tasks SET status='queued' WHERE id=?", (task,))
            features.retry(self.store, 'f-test')
            pump.assert_called_once_with(self.store)

    def test_followup_refreshes_combined_acceptance_prompt(self):
        self.worker('frontend')
        self.worker('backend')
        item = self.integrate()
        self.store.write("UPDATE features SET prompt='New acceptance criteria',status='building' WHERE id='f-test'")
        self.integrate()
        self.assertEqual(self.store.task(item['integration_task'])['prompt'], 'New acceptance criteria')


if __name__ == '__main__':
    unittest.main()
