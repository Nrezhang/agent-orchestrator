"""Conversation controls and durable human input, without provider processes."""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_orchestrator import commands, demo, engine, lead_chat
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

    def test_plain_option_label_does_not_remap_numeric_stored_value(self):
        options = [{'label': 'Small', 'value': '2'}, {'label': 'Large', 'value': '20'}]
        number = self.store.question('lead', 'Which size?', 'decision', options=options)
        self.running('busy')
        commands.execute(self.store, 'lead', 'Small')
        self.assertEqual(self.store.one('SELECT decision_answer FROM lead_queue WHERE decision_id=?', (number,))['decision_answer'], '2')

    def test_plain_reply_uses_the_existing_durable_answer_path(self):
        number = self.store.question('lead', 'Which database?', 'decision', options=['SQLite', 'Postgres'])
        self.running('busy')
        commands.execute(self.store, 'lead', 'Use SQLite')
        self.assertEqual(self.store.one('SELECT decision_answer FROM lead_queue WHERE decision_id=?', (number,))['decision_answer'], 'SQLite')
        self.assertIn('Selected answer: SQLite', self.store.one('SELECT prompt FROM lead_queue')['prompt'])

    def test_ambiguous_reply_keeps_decisions_open_and_does_not_queue(self):
        first = self.store.question('lead', 'Which size should the report use?', 'decision', options=['Small', 'Large'])
        second = self.store.question('lead', 'Choose a size for the preview.', 'decision')
        with self.assertRaisesRegex(ValueError, 'Choose the question'):
            commands.execute(self.store, 'lead', 'Small')
        self.assertEqual(self.store.rows('SELECT * FROM lead_queue'), [])
        self.assertEqual(len(self.store.rows('SELECT * FROM inbox WHERE closed IS NULL AND id IN (?,?)', (first, second))), 2)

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

    def test_new_message_does_not_answer_pending_decision(self):
        decision = self.store.question('lead', 'Which scope?', category='decision')
        with patch('agent_orchestrator.engine.start', return_value='r-fake'):
            commands.execute(self.store, 'lead', 'What is the progress?')
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (decision,))['closed'])
        self.assertEqual(self.store.one('SELECT * FROM lead_queue')['prompt'], 'What is the progress?')

    def test_accepted_replacement_prevents_retry_of_earlier_decision_images(self):
        import base64
        image = Path(self.temp.name) / 'original.gif'
        image.write_bytes(base64.b64decode('R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=='))
        decision = self.store.question('lead', 'Which design?', category='decision')
        with patch('agent_orchestrator.engine.start', side_effect=ValueError('reservation failed')):
            with self.assertRaisesRegex(ValueError, 'reservation failed'):
                commands.execute(self.store, 'lead', f'/answer {decision} Original', [image])
        old = self.store.one('SELECT id FROM lead_queue WHERE decision_id=?', (decision,))['id']
        image.unlink()
        self.running('r-busy')
        commands.execute(self.store, 'lead', f'/answer {decision} Corrected')
        replacement = self.store.one('SELECT * FROM lead_queue WHERE failure IS NULL')
        self.assertEqual(self.store.one('SELECT answer_queue FROM inbox WHERE id=?', (decision,))['answer_queue'], replacement['id'])
        self.store.write("UPDATE runs SET status='finished' WHERE id='r-busy'")
        with patch('agent_orchestrator.engine.start') as start:
            with self.assertRaisesRegex(ValueError, 'different reply'):
                commands.execute(self.store, 'lead', f'/retry {old}')
            start.assert_not_called()
            lead_chat.pump(self.store)
            self.assertEqual(start.call_count, 1)
            self.assertTrue(start.call_args.args[2].endswith('Selected answer: Corrected'))
        with self.store.db:
            lead_chat.close_decision(self.store, replacement)
        self.assertIsNotNone(self.store.one('SELECT closed FROM inbox WHERE retry_queue=?', (old,))['closed'])

    def test_numbered_choice_keeps_original_question_in_durable_answer(self):
        self.running('r-busy')
        decision = self.store.question('lead', 'Which feature should be checked?', category='decision')
        self.store.write('UPDATE inbox SET options=? WHERE id=?',
                         ('[{"label":"Search","value":"feature-search"}]', decision))
        commands.execute(self.store, 'lead', f'/answer {decision} 1')
        queued = self.store.one('SELECT * FROM lead_queue')
        self.assertIn('Which feature should be checked?', queued['prompt'])
        self.assertIn('Selected answer: feature-search', queued['prompt'])
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (decision,))['closed'])

    def test_two_reviewers_answering_one_lead_decision_enqueue_once(self):
        self.running('r-busy')
        number = self.store.question('lead', 'Which task needs repair?', category='decision')
        second = Store(self.store.root)
        self.addCleanup(second.close)
        submit = lead_chat.submit

        def submit_after_both_read(store, *args, **kwargs):
            if store is self.store:
                commands.execute(second, 'lead', f'/answer {number} Repair navigation')
            return submit(store, *args, **kwargs)

        with patch.object(lead_chat, 'submit', side_effect=submit_after_both_read):
            with self.assertRaisesRegex(ValueError, 'different reply'):
                commands.execute(self.store, 'lead', f'/answer {number} Repair design')
        queued = self.store.rows('SELECT prompt FROM lead_queue')
        self.assertEqual(len(queued), 1)
        self.assertIn('Selected answer: Repair navigation', queued[0]['prompt'])
        decision = self.store.one('SELECT answer,closed,answer_queue FROM inbox WHERE id=?', (number,))
        self.assertIsNone(decision['answer'])
        self.assertIsNone(decision['closed'])
        self.assertEqual(decision['answer_queue'], self.store.one('SELECT id FROM lead_queue')['id'])

    def test_failed_enqueue_keeps_lead_decision_open(self):
        number = self.store.question('lead', 'Which task needs repair?', category='decision')
        self.store.write("""CREATE TRIGGER reject_queue BEFORE INSERT ON lead_queue
                            BEGIN SELECT RAISE(ABORT, 'queue unavailable'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'queue unavailable'):
            commands.execute(self.store, 'lead', f'/answer {number} Repair design')
        self.assertEqual(self.store.one('SELECT closed,answer FROM inbox WHERE id=?', (number,)),
                         {'closed': None, 'answer': None})
        self.assertEqual(self.store.rows('SELECT id FROM lead_queue'), [])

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

    def test_decision_completion_rolls_back_together_and_recovers_old_open_items(self):
        item = self.store.one("SELECT * FROM lead_questions WHERE id='q-demo'")
        number = item['inbox_id']
        self.store.write("""CREATE TRIGGER fail_close BEFORE UPDATE OF closed ON inbox
                            BEGIN SELECT RAISE(ABORT, 'close failed'); END""")

        def reserve_reply(*args, **kwargs):
            self.store.write("UPDATE lead_questions SET status='answering',response_run='r-demo-active' WHERE id='q-demo'")
            self.store.write('UPDATE inbox SET answer=? WHERE id=?', (kwargs['decision_answer'], number))

        with patch.object(engine, 'resume_question_agent', side_effect=reserve_reply):
            commands.execute(self.store, 'lead', f'/answer {number} Keep them')
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'close failed'):
            engine.finish_question(self.store, item, 'Keep them')
        for recovering in (False, True):
            if recovering:
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'close failed'):
                    engine.recover_questions(self.store)
            self.assertEqual(self.store.one("SELECT status FROM lead_questions WHERE id='q-demo'")['status'], 'answering')
            self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (number,))['closed'])
        self.store.write('DROP TRIGGER fail_close')
        engine.recover_questions(self.store)
        self.assertEqual(self.store.one("SELECT status FROM lead_questions WHERE id='q-demo'")['status'], 'answered')
        self.assertIsNotNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (number,))['closed'])
        self.store.write('UPDATE inbox SET closed=NULL WHERE id=?', (number,))
        with patch.object(engine, 'start') as start:
            engine.recover_questions(self.store)
            start.assert_not_called()
        recovered = self.store.one('SELECT closed,answer FROM inbox WHERE id=?', (number,))
        self.assertIsNotNone(recovered['closed'])
        self.assertEqual(recovered['answer'], 'Keep them')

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

    def test_recovery_restores_decision_after_reservation_before_delivery(self):
        from agent_orchestrator import engine

        decision = self.store.question('lead', 'Which design?', category='decision')
        queued = self.store.write("""INSERT INTO lead_queue(chat,prompt,kind,decision_id,decision_answer)
                                    VALUES('lead','First design','chat',?,'First design')""", (decision,))
        self.store.write('UPDATE inbox SET answer_queue=? WHERE id=?', (queued, decision))
        with patch.object(engine, 'has_commit', return_value=True), patch.object(engine.subprocess, 'Popen') as popen:
            popen.return_value.pid = 999999
            run = engine.start(self.store, 'lead', 'First design', queued_id=queued)
        self.store.close()
        self.store = Store(Path(self.temp.name))
        with patch.object(engine.os, 'kill', side_effect=ProcessLookupError):
            engine.recover(self.store)
        self.assertEqual(self.store.one('SELECT status FROM runs WHERE id=?', (run,))['status'], 'interrupted')
        restored = self.store.one('SELECT * FROM lead_queue WHERE id=?', (queued,))
        self.assertEqual(restored['decision_id'], decision)
        self.assertEqual(restored['decision_answer'], 'First design')
        self.assertIsNotNone(restored['failure'])
        self.assertIsNone(self.store.one('SELECT answer_queue FROM inbox WHERE id=?', (decision,))['answer_queue'])
        with patch.object(engine, 'start', return_value='r-retry') as start:
            commands.execute(self.store, 'lead', f'/retry {queued}')
            start.assert_called_once_with(self.store, 'lead', 'First design', 'chat', queued_id=queued)
        self.assertEqual(self.store.one('SELECT answer_queue FROM inbox WHERE id=?', (decision,))['answer_queue'], queued)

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
            engine.start(self.store, 'lead', 'Queued', 'chat', queued_id=queued)
            self.assertEqual(self.store.rows('SELECT * FROM lead_queue'), [])
            with self.assertRaisesRegex(ValueError, 'already consumed'):
                engine.start(self.store, 'lead', 'Queued', 'chat', queued_id=queued)
            self.assertEqual(process.call_count, 1)
