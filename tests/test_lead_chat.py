"""Conversation controls and durable human input, without provider processes."""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_orchestrator import commands, demo, lead_chat
from agent_orchestrator.store import Store


class LeadChat(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name))
        demo.seed(self.store)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def running(self, name):
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES(?,?,?,?,?,?)",
                         (name, 'lead', name, 'chat', 'running', time.time()))

    def test_message_receipt_migration_preserves_existing_history(self):
        root = Path(self.temp.name) / 'legacy'
        root.mkdir()
        with sqlite3.connect(root / 'orchestrator.sqlite3') as db:
            db.execute('CREATE TABLE messages (id INTEGER PRIMARY KEY,chat TEXT,role TEXT,text TEXT,ts REAL)')
            db.execute("INSERT INTO messages VALUES(1,'legacy-chat','desk','Existing history',0)")
        migrated = Store(root)
        try:
            self.assertEqual(migrated.one('SELECT text,delivery_queue FROM messages'),
                             {'text': 'Existing history', 'delivery_queue': None})
        finally:
            migrated.close()

    def test_busy_lead_keeps_messages_in_fifo_across_reopen(self):
        self.running('r-busy')
        with patch('agent_orchestrator.engine.start') as start:
            commands.execute(self.store, 'lead', 'First new request')
            commands.execute(self.store, 'lead', 'Second new request')
            start.assert_not_called()
        self.store.close()
        self.store = Store(Path(self.temp.name))
        self.assertEqual([q['prompt'] for q in self.store.rows('SELECT * FROM lead_queue ORDER BY id')],
                         ['First new request', 'Second new request'])
        self.store.write("UPDATE runs SET status='finished' WHERE id='r-busy'")
        def start(store, chat, prompt, kind, queued_id):
            self.store.write('DELETE FROM lead_queue WHERE id=?', (queued_id,))
            self.running('r-' + str(queued_id))
            return 'r-' + str(queued_id)
        with patch('agent_orchestrator.engine.start', side_effect=start) as launch:
            lead_chat.pump(self.store)
            self.assertEqual(launch.call_args.args[2], 'First new request')
            lead_chat.pump(self.store)
            self.assertEqual(launch.call_count, 1)
            self.store.write("UPDATE runs SET status='finished' WHERE chat='lead'")
            lead_chat.pump(self.store)
            self.assertEqual(launch.call_args.args[2], 'Second new request')

    def test_new_message_does_not_answer_pending_decision(self):
        decision = self.store.question('lead', 'Which scope?', category='decision')
        with patch('agent_orchestrator.engine.start', return_value='r-fake'):
            commands.execute(self.store, 'lead', 'What is the progress?')
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (decision,))['closed'])
        self.assertEqual(self.store.one('SELECT * FROM lead_queue')['prompt'], 'What is the progress?')

    def test_exact_option_includes_open_ended_topic_matches(self):
        from agent_orchestrator.inbox import route_reply
        reports = {'id': 1, 'question': 'Which database should reports use?',
                   'options': ['SQLite', 'Postgres']}
        for question in ('Choose a database for events.', 'Name a database for events.',
                         'Specify a database for events.', 'Describe the database for events.'):
            events = {'id': 2, 'question': question, 'options': []}
            with self.subTest(question=question):
                for reply in ('SQLite', 'Yes, SQLite', 'Use SQLite'):
                    self.assertEqual(route_reply([reports], reply), (1, []))
                    self.assertEqual(route_reply([events], reply), (2, []))
                    self.assertEqual(route_reply([reports, events], reply), (None, [reports, events]))

    def test_unclassified_option_subject_requires_destination_selection(self):
        from agent_orchestrator.inbox import route_reply
        preview = {'id': 2, 'question': 'Which size should the preview use?', 'options': []}
        for question in ('Choose a size for the report.', 'Name a size for the report.',
                         'Specify the report size.', 'Set the report size.'):
            report = {'id': 1, 'question': question, 'options': ['Small', 'Large']}
            with self.subTest(question=question):
                for reply in ('Small', 'Large', 'Use Small'):
                    self.assertEqual(route_reply([report], reply), (1, []))
                    self.assertEqual(route_reply([report, preview], reply), (None, [report, preview]))
                    self.assertEqual(route_reply([preview, report], reply), (None, [preview, report]))

    def test_unclassified_free_text_subject_remains_an_exact_option_candidate(self):
        from agent_orchestrator.inbox import route_reply
        report = {'id': 1, 'question': 'Which size should the report use?', 'options': ['Small', 'Large']}
        for question in ('Choose a size for the preview.', 'Name a size for the preview.',
                         'Specify the preview size.', 'Describe the preview size.'):
            preview = {'id': 2, 'question': question, 'options': []}
            with self.subTest(question=question):
                for reply in ('Small', 'Large', 'Use Small'):
                    self.assertEqual(route_reply([report, preview], reply), (None, [report, preview]))
                    self.assertEqual(route_reply([preview, report], reply), (None, [preview, report]))

    def test_inline_alternatives_keep_plausible_open_ended_destinations(self):
        from agent_orchestrator.inbox import route_reply
        report = {'id': 1, 'question': 'Should the reports use Small or Large?', 'options': []}
        for question in ('Which size should the preview use?', 'Choose a size for the preview.'):
            preview = {'id': 2, 'question': question, 'options': []}
            with self.subTest(question=question):
                for reply in ('Small', 'Large'):
                    self.assertEqual(route_reply([report], reply), (1, []))
                    self.assertEqual(route_reply([report, preview], reply), (None, [report, preview]))
                    self.assertEqual(route_reply([preview, report], reply), (None, [preview, report]))
        report['question'] = 'Should the reports use SQLite or Postgres?'
        preview['question'] = 'Which color should the preview use?'
        self.assertEqual(route_reply([report, preview], 'SQLite'), (1, []))

    def test_typed_values_keep_unclassified_destinations_with_or_without_options(self):
        from agent_orchestrator.inbox import route_reply
        for options in (['SQLite', 'Postgres'], []):
            reports = {'id': 1, 'question': 'Which database should reports use?', 'options': options}
            for question in ('Choose a storage engine for events.', 'Name a storage engine for events.',
                             'Specify the storage engine for events.', 'Describe the storage engine for events.',
                             'Which storage engine should events use?'):
                events = {'id': 2, 'question': question, 'options': []}
                with self.subTest(options=options, question=question):
                    for reply in ('SQLite', 'Yes, SQLite', 'Use SQLite'):
                        self.assertEqual(route_reply([reports], reply), (1, []))
                        self.assertEqual(route_reply([reports, events], reply), (None, [reports, events]))
                        self.assertEqual(route_reply([events, reports], reply), (None, [events, reports]))

    def test_punctuated_unclassified_replies_need_a_question_destination(self):
        self.store.write('UPDATE inbox SET closed=1')
        self.running('busy')
        recipients = self.store.question('lead', 'Who should receive notifications?', 'decision')
        owner = self.store.question('lead', 'Who should own the rollout?', 'decision')
        for reply in ('Alice, Bob, and Carol.', 'ops@example.com', "Alice & Bob (on-call)",
                      'Alice; Bob; Carol', '👩‍💻 Operations', 'Alice\nBob'):
            with self.subTest(reply=reply):
                result = commands.execute(self.store, 'lead', reply)
                self.assertIn(f'/answer {recipients}', result)
                self.assertIn(f'/answer {owner}', result)
                self.assertIn('New message to Lead', result)
                self.assertFalse(self.store.rows('SELECT id FROM lead_queue'))
                self.assertEqual(self.store.one('SELECT count(*) n FROM inbox WHERE closed IS NULL AND answer IS NULL')['n'], 2)

    def test_color_answer_and_unrelated_request(self):
        self.running('busy')
        number = self.store.question('lead', 'Which color should the header use?', 'decision')
        commands.execute(self.store, 'lead', 'Delete the obsolete migration')
        self.assertEqual(self.store.one('SELECT prompt FROM lead_queue')['prompt'], 'Delete the obsolete migration')
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (number,))['closed'])
        commands.execute(self.store, 'lead', 'Midnight blue')
        self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (number,))['answer'], 'Midnight blue')

    def test_use_requires_subject_evidence_and_unrelated_request_enters_queue(self):
        self.running('busy')
        number = self.store.question('lead', 'Which color should the header use?', 'decision')
        clarification = commands.execute(self.store, 'lead', 'Use PostgreSQL')
        self.assertIn(f'/answer {number}', clarification)
        self.assertFalse(self.store.rows('SELECT id FROM lead_queue'))
        request = 'Translate the onboarding guide into Spanish'
        commands.execute(self.store, 'lead', request)
        self.assertEqual(self.store.one('SELECT prompt FROM lead_queue')['prompt'], request)
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (number,))['closed'])

    def test_database_choice_with_additional_instruction_requires_clarification(self):
        self.running('busy')
        number = self.store.question('lead', 'Which database should the worker use?', 'decision')
        clarification = commands.execute(self.store, 'lead', 'Use PostgreSQL to store events')
        self.assertIn(f'/answer {number}', clarification)
        self.assertIn('New message to Lead', clarification)
        self.assertFalse(self.store.rows('SELECT id FROM lead_queue'))
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (number,))['closed'])

    def test_shared_topic_alone_cannot_close_a_decision(self):
        self.running('busy')
        number = self.store.question('lead', 'Should exports be public?', 'decision')
        requests = ['Document the exports API', 'Use the exports API to build a dashboard']
        for request in requests:
            commands.execute(self.store, 'lead', request)
        self.assertEqual([row['prompt'] for row in self.store.rows('SELECT prompt FROM lead_queue ORDER BY id')], requests)
        clarification = commands.execute(self.store, 'lead', 'The exports API')
        self.assertIn(f'/answer {number}', clarification)
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (number,))['closed'])

    def test_retention_request_is_queued_while_database_decision_stays_open(self):
        self.running('busy')
        number = self.store.question('lead', 'Should we keep the current database?', 'decision')
        request = 'Keep the database backups for 90 days'
        commands.execute(self.store, 'lead', request)
        self.assertEqual(self.store.one('SELECT prompt FROM lead_queue')['prompt'], request)
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (number,))['closed'])
        commands.execute(self.store, 'lead', 'Keep the current database')
        self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (number,))['answer'],
                         'Keep the current database')

    def test_run_instruction_leaves_avoid_question_open(self):
        self.running('busy')
        number = self.store.question('lead', 'What command should the worker avoid?', 'decision')
        commands.execute(self.store, 'lead', 'Run pytest -q')
        self.assertEqual(self.store.one('SELECT prompt FROM lead_queue')['prompt'], 'Run pytest -q')
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (number,))['closed'])

    def test_unfamiliar_short_answer_offers_destination(self):
        self.running('busy')
        number = self.store.question('lead', 'Which milestone should we target?', 'decision')
        clarification = commands.execute(self.store, 'lead', 'Aurora')
        self.assertIn(f'/answer {number}', clarification)
        self.assertIn('New message to Lead', clarification)
        self.assertFalse(self.store.rows('SELECT id FROM lead_queue'))
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (number,))['closed'])

    def test_shared_action_needs_a_matching_object(self):
        self.running('busy')
        number = self.store.question('lead', 'Which button should we remove?', 'decision')
        request = 'Remove the obsolete migration'
        commands.execute(self.store, 'lead', request)
        self.assertEqual(self.store.one('SELECT prompt FROM lead_queue')['prompt'], request)
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (number,))['closed'])
        commands.execute(self.store, 'lead', 'Remove the obsolete button')
        self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (number,))['answer'],
                         'Remove the obsolete button')

    def test_displayed_label_precedes_other_stored_values(self):
        self.running('busy')
        options = [{'label': 'Preview', 'value': 'staging'}, {'label': 'Staging', 'value': 'staging-cluster'}]
        number = self.store.question('lead', 'Which deployment?', 'decision', options)
        commands.execute(self.store, 'lead', 'Staging')
        self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (number,))['answer'], 'staging-cluster')

    def test_single_quantity_question_records_numeric_answer(self):
        self.running('busy')
        number = self.store.question('lead', 'How many retries should we allow?', 'decision')
        commands.execute(self.store, 'lead', '3')
        self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (number,))['answer'], '3')
        self.assertIn('Selected answer: 3', self.store.one('SELECT prompt FROM lead_queue')['prompt'])

    def test_choice_number_precedes_numeric_stored_value(self):
        self.running('busy')
        options = [{'label': 'Small', 'value': '2'}, {'label': 'Large', 'value': '20'}]
        for explicit in (False, True):
            number = self.store.question('lead', 'Which size?', 'decision', options=options)
            commands.execute(self.store, 'lead', f'/answer {number} 2' if explicit else '2')
            self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (number,))['answer'], '20')

    def test_numbered_choice_keeps_original_question_in_durable_answer(self):
        self.running('r-busy')
        decision = self.store.question('lead', 'Which feature should be checked?', category='decision')
        self.store.write('UPDATE inbox SET options=? WHERE id=?',
                         ('[{"label":"Search","value":"feature-search"}]', decision))
        commands.execute(self.store, 'lead', f'/answer {decision} 1')
        queued = self.store.one('SELECT * FROM lead_queue')
        self.assertIn('Which feature should be checked?', queued['prompt'])
        self.assertIn('Selected answer: feature-search', queued['prompt'])
        self.assertIsNotNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (decision,))['closed'])

    def test_new_message_ignores_other_projects_and_informational_items(self):
        self.running('busy')
        self.store.write("INSERT INTO projects VALUES('p-other','/example/other','Other')")
        self.store.write("""INSERT INTO chats(id,project,name,role,skill,skill_path,cwd,status,created,updated)
                            VALUES('lead-other','p-other','Lead','lead','find-skills','','/example/other','idle',0,0)""")
        options = [{'label': 'Blue', 'value': 'midnight blue'}]
        other = self.store.question('lead-other', 'Which color?', 'decision', options)
        self.store.question('lead', 'Preview color', 'notice', options)
        self.store.question('lead', 'Review required: color', 'notice', options)
        commands.execute(self.store, 'lead', 'Blue')
        self.assertEqual(self.store.one('SELECT prompt FROM lead_queue')['prompt'], 'Blue')
        with self.assertRaisesRegex(ValueError, 'different project'):
            commands.execute(self.store, 'lead', f'/answer {other} Blue')
        self.assertFalse(self.store.rows('SELECT id FROM inbox WHERE closed IS NOT NULL'))

    def test_asking_about_an_option_does_not_select_it(self):
        self.running('busy')
        decision = self.store.question('lead', 'Use separate feature PRs?', 'decision',
                                       [{'label': 'Approve this split', 'value': 'Approve this split'}])
        commands.execute(self.store, 'lead', 'Approve this split?')
        self.assertEqual(self.store.one('SELECT prompt FROM lead_queue')['prompt'], 'Approve this split?')
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (decision,))['closed'])

    def test_lead_answer_claim_and_queue_roll_back_together(self):
        decision = self.store.question('lead', 'Which color?', 'decision', [{'label': 'Blue', 'value': 'midnight blue'}])
        self.store.db.execute("""CREATE TRIGGER refuse_queue BEFORE INSERT ON lead_queue
                                 BEGIN SELECT RAISE(ABORT,'queue unavailable'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'queue unavailable'):
            commands.execute(self.store, 'lead', 'yes, blue')
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (decision,))['closed'])
        self.store.db.execute('DROP TRIGGER refuse_queue')
        self.running('busy')
        commands.execute(self.store, 'lead', 'yes, blue')
        with self.assertRaisesRegex(ValueError, 'no longer open'):
            commands.execute(self.store, 'lead', f'/answer {decision} Blue')
        self.assertEqual(len(self.store.rows('SELECT id FROM lead_queue')), 1)
        self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (decision,))['answer'], 'midnight blue')

    def test_clear_preserves_thread_history_and_tasks_reset_refuses_active_work(self):
        self.store.write("UPDATE chats SET thread='thread-original' WHERE id='lead'")
        history = self.store.transcript('lead')
        tasks = self.store.tasks()
        commands.execute(self.store, 'lead', '/clear')
        self.assertEqual(self.store.transcript('lead'), history)
        self.assertEqual(self.store.tasks(), tasks)
        self.assertEqual(self.store.chat('lead')['thread'], 'thread-original')
        self.assertEqual(self.store.chat('lead')['display_after'], history[-1]['id'])
        self.running('r-busy')
        with self.assertRaisesRegex(ValueError, 'Wait for the Lead'):
            commands.execute(self.store, 'lead', '/reset')
        self.store.write("UPDATE runs SET status='finished' WHERE id='r-busy'")
        commands.execute(self.store, 'lead', '/reset')
        self.assertIsNone(self.store.chat('lead')['thread'])
        self.assertEqual(self.store.transcript('lead'), history)

    def test_failed_queue_entry_preserves_prompt_and_does_not_stall_following_message(self):
        self.store.write('INSERT INTO lead_queue(chat,prompt,kind) VALUES(?,?,?)', ('lead', 'Bad request', 'plan'))
        self.store.write('INSERT INTO lead_queue(chat,prompt,kind) VALUES(?,?,?)', ('lead', 'Good request', 'chat'))
        with patch('agent_orchestrator.engine.start', side_effect=[ValueError('cannot plan here'), 'r-next']) as start:
            lead_chat.pump(self.store)
        self.assertEqual(start.call_count, 2)
        self.assertIn('Bad request', self.store.rows("SELECT * FROM inbox WHERE question LIKE 'Run failed:%'")[0]['question'])

    def test_failed_worker_queue_keeps_retry_text_and_rejects_duplicate_retry(self):
        text = 'Retry this exact direction'
        with patch('agent_orchestrator.engine.skills.resolve', side_effect=ValueError('missing skill')):
            commands.activity(self.store, 'p-demo', 'design', None, 'direction', text)
        failure = self.store.one("SELECT * FROM inbox WHERE category='delivery' AND chat='design'")
        from agent_orchestrator.inbox import choices
        self.assertEqual(choices(failure)[0]['value'], text)
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy','design','','chat','running',0)")
        result = commands.activity(self.store, 'p-demo', 'design', failure['id'], 'retry', text)
        self.assertIn('saved', result)
        with self.assertRaises(ValueError):
            commands.activity(self.store, 'p-demo', 'design', failure['id'], 'retry', text)
        self.assertEqual(self.store.rows("SELECT prompt FROM lead_queue WHERE chat='design'"), [{'prompt': text}])

    def test_queued_answer_launch_failure_reopens_original_question_with_saved_text(self):
        number = self.store.one("SELECT inbox_id FROM lead_questions WHERE id='q-demo'")['inbox_id']
        result = commands.activity(self.store, 'p-demo', 'frontend', number, 'answer', 'Keep archived projects')
        self.assertIn('saved', result)
        self.store.write("UPDATE runs SET status='finished' WHERE chat='frontend'")
        with patch('agent_orchestrator.engine.skills.resolve', return_value=Path(self.temp.name)), \
                patch('agent_orchestrator.engine.subprocess.Popen', side_effect=OSError('cannot launch')):
            lead_chat.pump(self.store)
        self.assertEqual(self.store.one("SELECT status,response_run FROM lead_questions WHERE id='q-demo'"),
                         {'status': 'awaiting_user', 'response_run': None})
        self.assertEqual(self.store.one("SELECT closed,answer FROM inbox WHERE id=?", (number,)),
                         {'closed': None, 'answer': 'Keep archived projects'})
        self.assertEqual(self.store.rows("SELECT id FROM lead_queue"), [])

    def test_lead_answer_can_retry_in_activity_without_remapping_value(self):
        number = self.store.one("SELECT inbox_id FROM lead_questions WHERE id='q-demo'")['inbox_id']
        self.store.write("UPDATE inbox SET options=? WHERE id=?",
                         ('[{"label":"Two columns","value":"2"},{"label":"One column","value":"1"}]', number))
        result = commands.execute(self.store, 'lead', 'Two columns')
        self.assertIn('saved', result)
        self.assertEqual(self.store.one("SELECT answer FROM inbox WHERE id=?", (number,))['answer'], '2')
        with self.assertRaises(ValueError):
            commands.activity(self.store, 'p-demo', 'frontend', number, 'answer', '1')
        self.store.write("UPDATE runs SET status='finished' WHERE chat='frontend'")
        with patch('agent_orchestrator.engine.skills.resolve', return_value=Path(self.temp.name)), \
                patch('agent_orchestrator.engine.subprocess.Popen', side_effect=OSError('cannot launch')):
            lead_chat.pump(self.store)
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy-retry','frontend','','chat','running',0)")
        result = commands.activity(self.store, 'p-demo', 'frontend', number, 'answer', '2')
        self.assertIn('saved', result)
        self.assertEqual(self.store.one("SELECT answer FROM inbox WHERE id=?", (number,))['answer'], '2')
        queued = self.store.one('SELECT chat,prompt FROM lead_queue')
        self.assertEqual(queued['chat'], 'frontend')
        self.assertTrue(queued['prompt'].endswith('\n2'))
        self.assertTrue(any('Recorded answer: 2' in m['text'] for m in self.store.transcript('lead')))

    def test_feature_check_configuration_does_not_run_a_command(self):
        from agent_orchestrator import features
        with patch('agent_orchestrator.engine.verify') as verify:
            result = commands.execute(self.store, 'lead', '/feature-check python3 -m unittest')
            verify.assert_not_called()
        self.assertIn('has not been run', result)
        self.assertEqual(features.check_command(self.store, 'p-demo'), ['python3', '-m', 'unittest'])
        self.assertEqual(commands.execute(self.store, 'lead', '/features'),
                         'No features yet. Tell the Lead what you want to build.')

    def test_feature_retry_cannot_target_another_project(self):
        with patch('agent_orchestrator.features.retry') as retry:
            with self.assertRaises(ValueError):
                commands.execute(self.store, 'lead', '/feature-retry missing-feature')
            retry.assert_not_called()

    def test_background_error_is_logged_and_returned_to_the_editor(self):
        from agent_orchestrator.tui import background
        with self.assertRaises(ValueError):
            background(self.store.root, 'lead', '/unknown-command')
        self.assertIn('Unknown command', self.store.transcript('lead')[-1]['text'])

    def test_mediated_decision_keeps_validated_options(self):
        from agent_orchestrator import engine
        self.store.write("UPDATE lead_questions SET status='routing',inbox_id=NULL WHERE id='q-demo'")
        options = [{'label': 'Hide archived', 'value': 'Keep archived projects hidden'}]
        engine.resolve_worker_question(self.store, 'q-demo', {'question': 'Show archived?', 'options': options})
        import json
        item = self.store.one("SELECT i.* FROM inbox i JOIN lead_questions q ON q.inbox_id=i.id WHERE q.id='q-demo'")
        self.assertEqual(json.loads(item['options']), options)
        self.assertEqual(item['category'], 'decision')
        self.store.write("UPDATE lead_questions SET status='routing',inbox_id=NULL WHERE id='q-demo'")
        with self.assertRaisesRegex(ValueError, 'Decision options'):
            engine.resolve_worker_question(self.store, 'q-demo', {'question': 'Show archived?', 'options': [{'label': 'Invalid'}]})

    def test_reset_excludes_old_vision_from_new_question_mediation(self):
        from agent_orchestrator import engine
        self.store.message('lead', 'you', 'OLD VISION SHOULD STAY ARCHIVED')
        lead_chat.clear(self.store, 'lead', reset=True)
        self.store.message('lead', 'you', 'NEW VISION')
        self.store.write("INSERT INTO lead_questions(id,worker,lead,question,status,created) VALUES(?,?,?,?,?,?)",
                         ('q-new', 'design', 'lead', 'Choose approach', 'pending', time.time()))
        with patch('agent_orchestrator.engine.start') as start:
            engine.pump_questions(self.store)
        prompt = start.call_args.args[2]
        self.assertIn('NEW VISION', prompt)
        self.assertNotIn('OLD VISION', prompt)

    def test_clear_keeps_vision_for_question_mediation(self):
        from agent_orchestrator import engine
        self.store.message('lead', 'you', 'KEEP ORIGINAL VISION')
        lead_chat.clear(self.store, 'lead')
        self.store.write("INSERT INTO lead_questions(id,worker,lead,question,status,created) VALUES(?,?,?,?,?,?)",
                         ('q-new', 'design', 'lead', 'Choose approach', 'pending', time.time()))
        with patch('agent_orchestrator.engine.start') as start:
            engine.pump_questions(self.store)
        self.assertIn('KEEP ORIGINAL VISION', start.call_args.args[2])

    def test_run_reservation_consumes_queue_once_and_rolls_back_when_busy(self):
        from agent_orchestrator import engine
        queued = self.store.write('INSERT INTO lead_queue(chat,prompt,kind) VALUES(?,?,?)', ('lead', 'Queued', 'chat'))
        self.running('r-busy')
        with patch.object(engine, 'has_commit', return_value=True), patch('agent_orchestrator.engine.subprocess.Popen') as process:
            with self.assertRaisesRegex(ValueError, 'already has a running turn'):
                engine.start(self.store, 'lead', 'Queued', 'chat', queued_id=queued)
            self.assertEqual(self.store.one('SELECT id FROM lead_queue')['id'], queued)
            process.assert_not_called()
            self.store.write("UPDATE runs SET status='finished' WHERE id='r-busy'")
            process.return_value.pid = 999999
            run = engine.start(self.store, 'lead', 'Queued', 'chat', queued_id=queued)
            self.assertEqual(self.store.one('SELECT reserved_run FROM lead_queue WHERE id=?', (queued,))['reserved_run'], run)
            with self.assertRaisesRegex(ValueError, 'already consumed'):
                engine.start(self.store, 'lead', 'Queued', 'chat', queued_id=queued)
            self.assertEqual(process.call_count, 1)
