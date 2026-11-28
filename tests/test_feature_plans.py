from contextlib import closing
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_orchestrator import commands, engine, features, planning
from agent_orchestrator.store import Store


class FeaturePlans(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'project'
        self.root.mkdir()
        subprocess.run(['git', 'init', '-qb', 'main'], cwd=self.root, check=True)
        subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                        'commit', '-qm', 'Initial', '--allow-empty'], cwd=self.root, check=True)
        self.collection = Path(temp.name) / 'collection'
        env = patch.dict(os.environ, {'AGENT_ORCHESTRATOR_SKILLS_ROOT': str(self.collection),
                                      'HOME': str(Path(temp.name) / 'home'), 'CODEX_HOME': str(Path(temp.name) / 'codex')})
        env.start()
        self.addCleanup(env.stop)
        skill = self.collection / '.agents/skills/testing/SKILL.md'
        skill.parent.mkdir(parents=True)
        skill.write_text('Test skill')
        self.store = Store(Path(temp.name) / 'state')
        self.addCleanup(self.store.close)
        engine.project(self.store, self.root)
        self.lead = self.store.one("SELECT * FROM chats WHERE role='lead'")

    def group(self, title, **extra):
        return dict(title=title, criteria='Works as requested', tasks=[
            {'title': title, 'prompt': 'Implement it', 'skill': 'testing'}], **extra)

    def test_overlapping_features_wait_for_every_predecessor(self):
        groups = [self.group('Navigation'), self.group('Colors'), self.group('Combined')]
        for group, paths in zip(groups, [['ui.py'], ['style.py'], ['ui.py', 'style.py']]):
            group['tasks'][0]['expected_files'] = paths
        planning.record(self.store, self.lead, {'features': groups}, '', automatic=True)
        first, second, combined = self.store.rows('SELECT * FROM features ORDER BY rowid')
        self.assertEqual([first['status'], second['status'], combined['status']], ['building', 'building', 'waiting'])
        dependencies = self.store.rows('SELECT prerequisite FROM feature_dependencies WHERE feature=?', (combined['id'],))
        self.assertEqual({row['prerequisite'] for row in dependencies}, {first['id'], second['id']})
        self.assertFalse(features.release_dependencies(self.store, combined['id']))
        features.retry(self.store, combined['id'])
        self.assertEqual(features.feature(self.store, combined['id'])['status'], 'waiting')

    def test_same_feature_tasks_queue_on_file_or_directory_overlap(self):
        group = self.group('UI')
        group['tasks'] = [dict(title=title, skill='testing', prompt='Implement', expected_files=files)
                          for title, files in [('First', ['ui/']), ('Second', ['ui/cards.py']), ('Independent', ['api.py'])]]
        planning.record(self.store, self.lead, {'features': [group]}, '', automatic=True)
        first, second, independent = self.store.rows('SELECT * FROM tasks ORDER BY rowid')
        self.assertTrue(planning.task_ready(self.store, first))
        self.assertFalse(planning.task_ready(self.store, second))
        self.assertTrue(planning.task_ready(self.store, independent))
        self.store.write("UPDATE tasks SET status='verified' WHERE id=?", (first['id'],))
        self.assertTrue(planning.task_ready(self.store, second))

    def test_invalid_expected_paths_roll_back_the_plan(self):
        for path in ('../outside.py', '/absolute.py', 'ui/*.py'):
            group = self.group('UI')
            group['tasks'][0]['expected_files'] = [path]
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'relative file'):
                planning.record(self.store, self.lead, {'features': [group]}, '', automatic=True)
            self.assertEqual(self.store.rows('SELECT * FROM features'), [])

    def test_multiple_features_dependencies_and_followup_preserve_membership(self):
        groups = [self.group('Search'), self.group('Export', depends_on='Search')]
        planning.record(self.store, self.lead, {'features': groups}, '', automatic=True)
        search, export = self.store.rows('SELECT * FROM features ORDER BY rowid')
        self.assertEqual(export['depends_on'], search['id'])
        self.assertEqual(export['status'], 'waiting')
        planning.record(self.store, self.lead, {'features': [self.group('Expand export', id=export['id'])]}, '')
        self.assertEqual([t['feature'] for t in self.store.tasks()], [search['id'], export['id'], export['id']])
        self.assertEqual(self.store.one('SELECT count(*) n FROM features')['n'], 2)

    def test_followup_rechecks_confirmed_pr_state_while_feature_is_building(self):
        for number, state in enumerate(('CLOSED', 'MERGED'), 1):
            with self.subTest(state=state):
                planning.record(self.store, self.lead, {'features': [self.group(state)]}, '')
                feature = self.store.one("SELECT id FROM features WHERE title=?", (state,))
                url = f'https://github.com/test/repo/pull/{number}/'
                self.store.write("UPDATE features SET status='pr_open',pr=? WHERE id=?", (url, feature['id']))
                followup = {'features': [self.group('Extend', id=feature['id'])]}
                planning.record(self.store, self.lead, followup, '')
                with patch.object(features, 'gh', return_value=json.dumps({'state': state})):
                    features.refresh_pr(self.store, url)
                self.assertEqual(features.feature(self.store, feature['id'])['status'], 'building')
                with self.assertRaisesRegex(ValueError, 'PR is closed or merged'):
                    planning.record(self.store, self.lead, followup, '', automatic=True)
                self.assertEqual(len(self.store.rows('SELECT id FROM tasks WHERE feature=?', (feature['id'],))), 2)

    def test_invalid_later_feature_rolls_back_entire_request(self):
        groups = [self.group('Search'), self.group('Export', depends_on='missing')]
        with self.assertRaises(ValueError):
            planning.record(self.store, self.lead, {'features': groups}, '', automatic=True)
        for table in ('features', 'tasks', 'automatic_reviews'):
            self.assertFalse(self.store.rows('SELECT * FROM ' + table))

    def test_plan_split_approval_remembers_plan_only_mode_and_rolls_back_on_error(self):
        groups = [self.group('Search'), self.group('Export')]
        request = 'Do not build Search and Export as separate features'
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('r-plan',?,?,'plan','finished',1)",
                         (self.lead['id'], request))
        run = self.store.one("SELECT * FROM runs WHERE id='r-plan'")
        planning.prepare(self.store, self.lead, {'features': groups, 'review_skill': 'testing'}, run)
        number = self.store.one("SELECT inbox_id FROM feature_split_decisions")['inbox_id']
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('r-later',?,'other','autoplan','finished',2)",
                         (self.lead['id'],))
        skill = self.collection / '.agents/skills/testing/SKILL.md'
        skill.unlink()
        with self.assertRaises(ValueError):
            commands.execute(self.store, self.lead['id'], f'/answer {number} 2')
        self.assertIsNone(self.store.one("SELECT closed FROM inbox WHERE id=?", (number,))['closed'])
        self.assertFalse(self.store.tasks())
        skill.write_text('Test skill')
        commands.execute(self.store, self.lead['id'], f'/answer {number} 2')
        self.assertEqual([t['status'] for t in self.store.tasks()], ['planned', 'planned'])

    def test_invalid_proposal_cannot_leave_an_unusable_decision(self):
        groups = [self.group('Search'), dict(self.group('Export'), tasks=[])]
        run = {'kind': 'autoplan', 'prompt': 'Add search'}
        with self.assertRaisesRegex(ValueError, 'implementation tasks'):
            planning.prepare(self.store, self.lead, {'features': groups}, run)
        for table in ('features', 'tasks', 'inbox', 'automatic_reviews'):
            self.assertFalse(self.store.rows('SELECT * FROM ' + table))

    def test_keep_one_cannot_request_the_same_split_again(self):
        run = {'kind': 'autoplan', 'prompt': 'Add search\n' + planning.ONE_FEATURE}
        with self.assertRaisesRegex(ValueError, 'revised plan still splits'):
            planning.prepare(self.store, self.lead, {'features': [self.group('API'), self.group('UI')]}, run)
        self.assertFalse(self.store.tasks())
        self.assertFalse(self.store.rows("SELECT * FROM inbox"))

    def test_followup_split_uses_stored_criteria_and_can_be_cancelled_after_restart(self):
        planning.record(self.store, self.lead, {'features': [self.group('Search')]}, '')
        existing = self.store.one('SELECT id FROM features')
        groups = [dict(id=existing['id'], tasks=self.group('Expand search')['tasks']), self.group('Export')]
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('r',?,'Improve search','plan','finished',1)",
                         (self.lead['id'],))
        planning.prepare(self.store, self.lead, {'features': groups}, self.store.one('SELECT * FROM runs'))
        with closing(Store(self.store.root)) as reopened:
            item = reopened.one("SELECT * FROM inbox WHERE closed IS NULL")
            self.assertIn('Search: Works as requested', item['question'])
            commands.execute(reopened, self.lead['id'], f"/answer {item['id']} 3")
        self.assertEqual(len(self.store.tasks()), 1)
        self.assertEqual(self.store.rows("SELECT id FROM features"), [existing])

    def test_commit_handoff_rejects_extra_index_contents(self):
        def git(*args):
            subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                            *args], cwd=self.root, check=True, capture_output=True)
        git('switch', '-c', 'worker')
        (self.root / '.gitignore').write_text('.agents/\n')
        old = self.root / 'already-tracked.txt'
        old.write_text('original')
        git('add', '.gitignore', old.name)
        git('commit', '-m', 'base')
        planning.record(self.store, self.lead, {'features': [self.group('Search')]}, '')
        task = self.store.tasks()[0]
        self.store.write("UPDATE tasks SET chat=?,branch='worker' WHERE id=?", (self.lead['id'], task['id']))
        old.write_text('only in index')
        git('add', old.name)
        old.write_text('original')
        (self.root / 'wanted.txt').write_text('wanted')
        with self.assertRaisesRegex(ValueError, 'declared files'):
            planning.commit_reported_files(self.store, self.lead, ['wanted.txt'])
        self.assertEqual(engine.git(self.root, 'show', 'HEAD:' + old.name), 'original')
