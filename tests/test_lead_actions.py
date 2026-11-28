"""Conversational operations use recorded IDs and configured commands only."""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_orchestrator import commands, engine, features, lead_actions
from agent_orchestrator.store import Store


class LeadActions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name))
        self.addCleanup(self.store.close)
        self.store.write("INSERT INTO projects VALUES('p','/fixture','Project')")
        self.store.write("INSERT INTO projects VALUES('other','/other','Other')")
        for id_, role in (('lead', 'lead'), ('worker', 'worker')):
            self.store.write('''INSERT INTO chats(id,project,name,role,skill,skill_path,cwd,created,updated)
                VALUES(?,'p',?,?, 'implementation','/fixture/SKILL.md','/fixture',0,0)''', (id_, id_, role))
        self.lead = self.store.chat('lead')
        self.add_feature('f-one', 'Search')
        self.add_task('t-one', 'Backend', 'f-one')
        self.store.write("INSERT INTO automatic_reviews(task,skill,attempted) VALUES('t-one','qa',1)")

    def add_feature(self, id_, title, project='p'):
        self.store.write('''INSERT INTO features(id,project,title,prompt,base,target_branch,branch,review_skill,created,updated)
            VALUES(?,?,?,'Acceptance criteria','base','main',?,'qa',0,0)''', (id_, project, title, 'feature/' + id_))

    def add_task(self, id_, title, feature):
        self.store.write('''INSERT INTO tasks(id,project,chat,title,prompt,skill,skill_path,status,feature,created,updated)
            VALUES(?,'p','worker',?,'Original task scope','implementation','/fixture/SKILL.md','needs_review',?,0,0)''', (id_, title, feature))

    def test_status_and_context_include_existing_feature_and_evidence(self):
        result = lead_actions.execute(self.store, self.lead, {'action': 'status', 'feature': 'f-one'})
        self.assertIn('Search: building', result)
        self.assertIn('Backend: needs_review', result)
        data = json.loads(lead_actions.context(self.store, 'p'))
        self.assertEqual(data['features'][0]['id'], 'f-one')
        self.assertEqual(data['tasks'][0]['feature'], 'f-one')

    def test_ambiguous_feature_creates_actionable_choice_without_work(self):
        self.add_feature('f-two', 'Export')
        with patch.object(engine, 'start') as start:
            text = lead_actions.execute(self.store, self.lead, {'action': 'repair', 'instructions': 'Fix the edge case'})
        start.assert_not_called()
        self.assertIn('Choose the feature', text)
        item = self.store.one('SELECT * FROM inbox')
        self.assertEqual(item['category'], 'decision')
        self.assertEqual(json.loads(item['options']), [{'label': 'Search', 'value': 'f-one'}, {'label': 'Export', 'value': 'f-two'}])
        self.assertIn('Fix the edge case', item['question'])

    def test_target_and_command_validation_prevents_cross_project_actions(self):
        self.add_feature('f-other', 'Foreign feature', 'other')
        self.add_feature('f-two', 'Export')
        with patch.object(engine, 'verify') as verify:
            for op in ({'action': 'check', 'feature': 'f-other'},
                       {'action': 'check', 'feature': 'f-two', 'task': 't-one'},
                       {'action': 'check', 'task': 't-one', 'argv': ['unsafe']},
                       {'action': 'delete', 'task': 't-one'}):
                with self.subTest(op=op), self.assertRaises(ValueError):
                    lead_actions.execute(self.store, self.lead, op)
            with self.assertRaisesRegex(ValueError, 'Configure'):
                lead_actions.execute(self.store, self.lead, {'action': 'check', 'task': 't-one'})
        verify.assert_not_called()

    def test_check_uses_operator_configuration_and_review_uses_assigned_skill(self):
        (self.store.root / 'checks.json').write_text(json.dumps({'p': ['python3', '-m', 'unittest']}))
        with patch.object(engine, 'verify', return_value=0) as verify:
            self.assertIn('passed', lead_actions.execute(self.store, self.lead, {'action': 'check', 'task': 't-one'}))
        verify.assert_called_once_with(self.store, 't-one', ['python3', '-m', 'unittest'], inbox_id=None, inbox_revision=None)
        with patch.object(engine, 'review') as review:
            lead_actions.execute(self.store, self.lead, {'action': 'review', 'task': 't-one'})
        review.assert_called_once_with(self.store, 't-one', 'qa')

    def test_manually_dispatched_member_uses_feature_review_skill(self):
        self.store.write("DELETE FROM automatic_reviews WHERE task='t-one'")
        self.store.write("UPDATE features SET review_skill='find-bugs' WHERE id='f-one'")
        with patch.object(engine, 'review', return_value='review-run') as review:
            commands.execute(self.store, 'lead', '/review t-one')
        review.assert_called_once_with(self.store, 't-one', 'find-bugs', inbox_id=None, inbox_revision=None)

    def test_automatic_repairs_are_bounded_and_do_not_repeat_same_completion(self):
        with patch.object(engine, 'start', return_value='r-repair') as start:
            lead_actions.after_review(self.store, 't-one', ['Missing boundary check'])
            lead_actions.after_review(self.store, 't-one', ['Duplicate completion'])
            self.assertEqual(start.call_count, 1)
            self.assertEqual(self.store.task('t-one')['repair_attempts'], 1)
            self.assertEqual(self.store.one('SELECT attempted FROM automatic_reviews')['attempted'], 0)
            self.assertIn('Original task scope', start.call_args.args[2])
            self.store.write("UPDATE tasks SET status='needs_review' WHERE id='t-one'")
            lead_actions.after_review(self.store, 't-one', ['Second issue'])
            self.store.write("UPDATE tasks SET status='needs_review' WHERE id='t-one'")
            lead_actions.after_review(self.store, 't-one', ['Still failing'])
            self.assertEqual(start.call_count, 2)
            self.assertEqual(self.store.task('t-one')['status'], 'blocked')
            self.assertIn('after 2 automatic attempts', self.store.one('SELECT question FROM inbox')['question'])
            lead_actions.execute(self.store, self.lead, {'action': 'repair', 'task': 't-one', 'instructions': 'Use the clarified behavior'})
            self.assertEqual(start.call_count, 3)
            self.assertEqual(self.store.task('t-one')['repair_attempts'], 2)

    def test_worker_failure_routes_actual_check_output_to_repair(self):
        (self.store.root / 'checks.json').write_text(json.dumps({'p': ['test-script']}))
        self.store.write("""INSERT INTO checks(task,command,exit_code,output,revision,fingerprint,ts)
            VALUES('t-one','[]',1,'Boundary assertion failed','head','fingerprint',0)""")
        with patch.object(engine, 'verify', return_value=1), patch.object(engine, 'start') as start:
            lead_actions.after_worker(self.store, 't-one')
        self.assertIn('Boundary assertion failed', start.call_args.args[2])

    def test_legacy_tasks_are_not_automatically_repaired(self):
        self.store.write("UPDATE tasks SET feature=NULL WHERE id='t-one'")
        with patch.object(engine, 'verify') as verify, patch.object(engine, 'start') as start:
            lead_actions.after_worker(self.store, 't-one')
            lead_actions.after_review(self.store, 't-one', ['Integration issue'])
        verify.assert_not_called()
        start.assert_not_called()

    def test_combined_tree_failure_repairs_and_rechecks_same_feature(self):
        self.store.write("UPDATE tasks SET feature=NULL WHERE id='t-one'")
        self.store.write("UPDATE features SET integration_task='t-one',status='reviewing' WHERE id='f-one'")
        with patch.object(engine, 'start', return_value='r-repair') as start:
            lead_actions.after_review(self.store, 't-one', ['Frontend and backend contracts disagree'])
        self.assertEqual(self.store.one("SELECT status FROM features WHERE id='f-one'")['status'], 'repairing')
        self.assertIn('commit the repaired integration', start.call_args.args[2])
        self.store.write("UPDATE tasks SET status='needs_review' WHERE id='t-one'")
        with patch.object(features, 'retry') as retry:
            lead_actions.after_worker(self.store, 't-one')
        retry.assert_called_once_with(self.store, 'f-one')
        self.store.write("UPDATE tasks SET repair_attempts=2 WHERE id='t-one'")
        lead_actions.after_check_failure(self.store, 't-one', ['Combined test still fails'])
        feature = self.store.one("SELECT * FROM features WHERE id='f-one'")
        self.assertEqual(feature['status'], 'blocked')
        self.assertIn('repair budget exhausted', feature['error'])

    def test_feature_operations_target_combined_task_when_it_exists(self):
        self.store.write("UPDATE tasks SET feature=NULL WHERE id='t-one'")
        self.store.write("UPDATE features SET integration_task='t-one' WHERE id='f-one'")
        with patch.object(engine, 'review') as review:
            lead_actions.execute(self.store, self.lead, {'action': 'review', 'feature': 'f-one'})
        review.assert_called_once_with(self.store, 't-one', 'qa')

    def test_repair_waits_for_active_reviewer_and_keeps_feature_state_on_failure(self):
        self.store.write("UPDATE tasks SET feature=NULL WHERE id='t-one'")
        self.store.write("UPDATE features SET integration_task='t-one',status='blocked' WHERE id='f-one'")
        self.store.write('''INSERT INTO chats(id,project,parent,name,role,skill,skill_path,cwd,created,updated)
            VALUES('reviewer','p','worker','QA','reviewer','qa','/fixture/SKILL.md','/fixture',0,0)''')
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('r-review','reviewer','','review:t-one','running',0)")
        with patch.object(engine, 'start') as start, self.assertRaisesRegex(ValueError, 'Wait'):
            lead_actions.execute(self.store, self.lead, {'action': 'repair', 'feature': 'f-one'})
        start.assert_not_called()
        self.store.write("UPDATE runs SET status='finished' WHERE id='r-review'")
        with patch.object(engine, 'start', side_effect=ValueError('Missing skill')), self.assertRaisesRegex(ValueError, 'Missing skill'):
            lead_actions.execute(self.store, self.lead, {'action': 'repair', 'feature': 'f-one'})
        self.assertEqual(self.store.one("SELECT status FROM features WHERE id='f-one'")['status'], 'blocked')

    def test_manual_integration_repair_cannot_race_publication(self):
        self.store.write("UPDATE tasks SET feature=NULL WHERE id='t-one'")
        self.store.write("UPDATE features SET integration_task='t-one',status='publishing' WHERE id='f-one'")
        with patch.object(engine, 'start') as start:
            with self.assertRaisesRegex(ValueError, 'Wait for feature'):
                lead_actions.execute(self.store, self.lead, {'action': 'repair', 'feature': 'f-one'})
            self.store.write("UPDATE features SET status='blocked' WHERE id='f-one'")
            with features.locked(self.store, 'f-one'):
                with self.assertRaisesRegex(ValueError, 'Wait for feature'):
                    lead_actions.execute(self.store, self.lead, {'action': 'repair', 'feature': 'f-one'})
        start.assert_not_called()

    def test_member_repair_updates_existing_feature_and_cannot_race_publication(self):
        self.store.write("UPDATE features SET status='pr_open',pr='https://github.com/fixture/repo/pull/1',error='old' WHERE id='f-one'")
        with patch.object(engine, 'start'):
            lead_actions.execute(self.store, self.lead, {'action':'repair','task':'t-one'})
        feature = self.store.one("SELECT * FROM features WHERE id='f-one'")
        self.assertEqual(feature['status'], 'building')
        self.assertEqual(feature['error'], '')
        self.assertEqual(feature['pr'], 'https://github.com/fixture/repo/pull/1')
        self.store.write("UPDATE features SET status='publishing' WHERE id='f-one'")
        with patch.object(engine, 'start') as start, self.assertRaisesRegex(ValueError, 'Wait for feature'):
            lead_actions.execute(self.store, self.lead, {'action':'repair','task':'t-one'})
        start.assert_not_called()

    def test_task_id_repair_respects_member_and_integration_pr_closure(self):
        url = 'https://github.com/fixture/repo/pull/7'
        with patch.object(engine, 'start') as start:
            for integration, state, status in [(None, 'CLOSED', 'closed'), ('t-one', 'MERGED', 'building')]:
                with self.subTest(integration=integration):
                    self.store.write("UPDATE tasks SET feature=? WHERE id='t-one'", (None if integration else 'f-one',))
                    self.store.write("UPDATE features SET pr=?,status=?,integration_task=? WHERE id='f-one'",
                                     (url + '#comment', status, integration))
                    self.store.write("INSERT OR REPLACE INTO pull_requests(url,state,attempted) VALUES(?,?,0)", (url, state))
                    with self.assertRaisesRegex(ValueError, 'closed or merged'):
                        lead_actions.execute(self.store, self.lead, {'action':'repair','task':'t-one'})
                    lead_actions.after_review(self.store, 't-one', ['Findings'])
                    self.assertEqual(features.feature(self.store, 'f-one')['status'], status)
                    self.assertEqual(self.store.task('t-one')['repair_attempts'], 0)
            start.assert_not_called()

    def test_automatic_review_repair_waits_for_competing_feature_pump(self):
        entered, finished = threading.Event(), threading.Event()
        errors = []
        def repair():
            other = Store(self.store.root)
            try:
                entered.set()
                lead_actions.after_review(other, 't-one', ['Fix the boundary'])
            except Exception as exc:
                errors.append(exc)
            finally:
                other.close()
                finished.set()
        with patch.object(engine, 'start') as start:
            with features.locked(self.store, 'f-one'):
                thread = threading.Thread(target=repair)
                thread.start()
                self.assertTrue(entered.wait(1))
                self.assertFalse(finished.wait(.02))
            thread.join(timeout=2)
            self.assertTrue(finished.is_set())
            self.assertEqual(errors, [])
            start.assert_called_once()

    def test_controller_owned_lock_allows_its_scoped_integration_repair(self):
        self.store.write("UPDATE tasks SET feature=NULL WHERE id='t-one'")
        self.store.write("UPDATE features SET integration_task='t-one',status='integrating' WHERE id='f-one'")
        with features.locked(self.store, 'f-one'), patch.object(engine, 'start') as start:
            lead_actions.after_check_failure(self.store, 't-one', ['Resolve merge conflict'], integration_locked=True)
        start.assert_called_once()
        self.assertEqual(self.store.one("SELECT status FROM features WHERE id='f-one'")['status'], 'repairing')


if __name__ == '__main__':
    unittest.main()
