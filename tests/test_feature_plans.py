import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_orchestrator import engine, planning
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
        skill = self.root / '.agents/skills/testing/SKILL.md'
        skill.parent.mkdir(parents=True)
        skill.write_text('Test skill')
        self.store = Store(Path(temp.name) / 'state')
        self.addCleanup(self.store.close)
        engine.project(self.store, self.root)
        self.lead = self.store.one("SELECT * FROM chats WHERE role='lead'")

    def group(self, title, **extra):
        return dict(title=title, criteria='Works as requested', tasks=[
            {'title': title, 'prompt': 'Implement it', 'skill': 'testing'}], **extra)

    def test_multiple_features_dependencies_and_followup_preserve_membership(self):
        groups = [self.group('Search'), self.group('Export', depends_on='Search')]
        planning.record(self.store, self.lead, {'features': groups}, '', automatic=True)
        search, export = self.store.rows('SELECT * FROM features ORDER BY rowid')
        self.assertEqual(export['depends_on'], search['id'])
        self.assertEqual(export['status'], 'waiting')
        planning.record(self.store, self.lead, {'features': [self.group('Expand export', id=export['id'])]}, '')
        self.assertEqual([t['feature'] for t in self.store.tasks()], [search['id'], export['id'], export['id']])
        self.assertEqual(self.store.one('SELECT count(*) n FROM features')['n'], 2)

    def test_invalid_later_feature_rolls_back_entire_request(self):
        groups = [self.group('Search'), self.group('Export', depends_on='missing')]
        with self.assertRaises(ValueError):
            planning.record(self.store, self.lead, {'features': groups}, '', automatic=True)
        for table in ('features', 'tasks', 'automatic_reviews'):
            self.assertFalse(self.store.rows('SELECT * FROM ' + table))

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
