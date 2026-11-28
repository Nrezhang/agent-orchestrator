"""Real widget interactions against disposable ledgers; no live providers."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from textual.widgets import TabbedContent, RichLog, Select
from agent_orchestrator import demo
from agent_orchestrator.store import Store
from agent_orchestrator.textual_ui import OverseerApp, Composer, AgentCard


async def wait_for_log_row(pilot, log, text):
    async def find_row():
        while True:
            for index, line in enumerate(log.lines):
                if text in line.text:
                    return index
            await pilot.pause()

    return await asyncio.wait_for(find_row(), timeout=3)


class TextualWorkspace(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        limits = patch('agent_orchestrator.textual_ui.account_limits', return_value={'status': 'unavailable', 'windows': []})
        self.limits = limits.start()
        self.addCleanup(limits.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name))
        demo.seed(self.store)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    async def test_usage_bar_refreshes_totals_and_marks_partial_cost(self):
        from agent_orchestrator.textual_ui import usage_text
        from textual.widgets import Static
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            self.assertEqual(app.state['usage']['input_tokens'], 12400)
            bar = app.query_one('#usage', Static)
            self.assertIn('In 12,400', str(bar.render()))
            self.assertIn('Est. cost unavailable', str(bar.render()))
            self.assertIn('Account limits unavailable', str(bar.render()))
            self.store.write("UPDATE runs SET cost=.12 WHERE id='r-demo'")
            await app.refresh_state()
            self.assertIn('Est. $0.1200 (1/2 runs priced)', str(bar.render()))
            self.assertIn('Cached 4,000', str(bar.render()))
            self.limits.return_value = {'status': 'ready', 'windows': [
                {'name': 'codex', 'remaining_percent': 75, 'window_minutes': 300}]}
            await app.refresh_state()
            self.assertIn('codex 5h 75% left', str(bar.render()))
            self.assertGreater(bar.region.y, app.query_one('#workspace').region.y)
        self.assertIn('Est. $0.0000', usage_text({'estimated_cost': 0, 'priced_runs': 1, 'runs': 1}))
        self.assertIn('5h 70% left (stale)', usage_text({'account_limits': {
            'status': 'stale', 'windows': [{'name': '5h', 'remaining_percent': 70}]}}))
        text = usage_text({'account_limits': {'status': 'ready', 'windows': [
            {'name': 'codex', 'remaining_percent': 70, 'window_minutes': 300},
            {'name': 'codex', 'remaining_percent': 20, 'window_minutes': 10080}]}})
        self.assertIn('codex 5h 70% left', text)
        self.assertIn('codex 7d 20% left', text)

    async def test_typing_paste_delete_and_tabs_keep_input_and_logs_stable(self):
        app = OverseerApp(self.store, 'frontend', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            self.assertEqual(app.query_one('#main').region.width, app.query_one('#team').region.width)
            log = app.query_one('#chat', RichLog)
            with patch.object(log, 'clear', wraps=log.clear) as redraw:
                await pilot.press('h', 'i', 'backspace', 'shift+enter', 'x')
                self.assertEqual(composer.text, 'h\nx')
                from textual.events import Paste
                composer.post_message(Paste(' pasted\nsecond line'))
                await pilot.pause()
                self.assertIn('pasted\nsecond line', composer.text)
                await app.refresh_state()
                self.assertEqual(redraw.call_count, 0)
            await pilot.click('#--content-tab-questions-pane')
            self.assertEqual(app.query_one('#team-tabs', TabbedContent).active, 'questions-pane')
            self.assertIn('pasted', composer.text)

    async def test_agent_click_back_full_output_and_draft(self):
        self.store.message('frontend', 'tool', 'raw tool marker')
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            app.query_one(Composer).load_text('keep my draft')
            await pilot.click(app.cards['frontend'])
            await pilot.pause()
            self.assertEqual(app.selected, 'frontend')
            self.assertEqual(app.query_one('#team-tabs', TabbedContent).active, 'activity')
            self.assertEqual(app.lead_id, 'lead')
            self.assertEqual(app.query_one(Composer).text, 'keep my draft')
            await pilot.press('ctrl+r')
            self.assertTrue(app.raw_output)
            await pilot.click('#back')
            self.assertEqual(app.query_one('#team-tabs', TabbedContent).active, 'agents')
            self.assertEqual(app.focused, app.cards['frontend'])
            app.save_screenshot(str(Path(self.temp.name) / 'workspace.svg'))

    async def test_send_targets_lead_and_does_not_block_typing(self):
        import threading
        started, release = threading.Event(), threading.Event()
        def send(root, target, text):
            self.assertEqual((target, text), ('lead', '/tasks'))
            started.set()
            release.wait(3)
        app = OverseerApp(self.store, 'frontend')
        with patch('agent_orchestrator.textual_ui.background', side_effect=send):
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                composer = app.query_one(Composer)
                composer.load_text('/tasks')
                await pilot.press('enter')
                await pilot.pause()
                self.assertTrue(started.is_set())
                await pilot.press('n', 'e', 'x', 't')
                self.assertEqual(composer.text, 'next')
                self.assertTrue(app.sending)
                release.set()
                await app.workers.wait_for_complete()
                self.assertFalse(app.sending)

    async def test_decision_selection_is_explicit_and_keeps_new_message_draft(self):
        number = self.store.one("SELECT inbox_id FROM lead_questions WHERE id='q-demo'")['inbox_id']
        self.store.write('UPDATE inbox SET options=? WHERE id=?',
                         ('[{"label":"Hide archived","value":"Keep archived projects hidden"}]', number))
        app = OverseerApp(self.store, 'lead')
        with patch('agent_orchestrator.textual_ui.background') as send:
            async with app.run_test(size=(140, 50)) as pilot:
                await pilot.pause()
                composer = app.query_one(Composer)
                composer.load_text('New unrelated feature')
                self.assertEqual(app.decision_id, 0)
                app.query_one('#decision-select', Select).value = number
                await pilot.pause()
                self.assertEqual(composer.text, '')
                app.query_one('#decision-option', Select).value = '1'
                await pilot.pause()
                self.assertEqual(composer.text, '1')
                await pilot.press('enter')
                await app.workers.wait_for_complete()
                send.assert_called_once_with(app.root, 'lead', f'/answer {number} 1')
                app.query_one('#decision-select', Select).value = 0
                await pilot.pause()
                self.assertEqual(composer.text, 'New unrelated feature')

    async def test_ordinary_enter_asks_destination_and_retains_text_on_stale_choice(self):
        from textual.widgets import OptionList
        self.store.question('lead', 'Should exports be public?', category='decision')
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            composer.load_text('yes')
            composer.focus()
            await pilot.press('enter')
            options = app.screen.query_one(OptionList)
            self.assertEqual(options.option_count, 3)
            self.assertEqual(composer.text, 'yes')
            number = app.screen.questions[0]['id']
            self.store.write('UPDATE inbox SET closed=1 WHERE id=?', (number,))
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            self.assertEqual(composer.text, 'yes')
            self.assertFalse(self.store.rows('SELECT * FROM lead_queue'))
            self.assertIsNone(self.store.one('SELECT answer FROM inbox WHERE id=?', (number,))['answer'])

    async def test_long_open_ended_answer_preserves_text_and_selects_question(self):
        self.store.write('UPDATE inbox SET closed=1')
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy','lead','','plan','running',0)")
        recipients = self.store.question('lead', 'Who should receive notifications?', 'decision')
        owner = self.store.question('lead', 'Who should own the rollout?', 'decision')
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            for reply in ('The engineering on call team', 'Engineering on call team.',
                          'Alice, Bob, and Carol.', 'ops@example.com'):
                composer.load_text(reply)
                composer.focus()
                await pilot.press('enter')
                self.assertEqual([q['id'] for q in app.screen.questions], [recipients, owner])
                self.assertEqual(composer.text, reply)
                self.assertFalse(self.store.rows('SELECT id FROM lead_queue'))
                await pilot.press('escape')
                self.assertEqual(composer.text, reply)
            await pilot.press('enter', 'down', 'enter')
            await app.workers.wait_for_complete()
            self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (owner,))['answer'], reply)
            self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (recipients,))['closed'])
            self.assertIn(reply, self.store.one('SELECT prompt FROM lead_queue')['prompt'])
            request = 'Translate the onboarding guide into Spanish'
            composer.load_text(request)
            composer.focus()
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            self.assertEqual(self.store.rows('SELECT prompt FROM lead_queue ORDER BY id')[-1]['prompt'], request)
            self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (recipients,))['closed'])

    async def test_confirmation_to_either_or_question_retains_draft(self):
        self.store.write('UPDATE inbox SET closed=1')
        number = self.store.question('lead', 'Should exports be public or private?', 'decision')
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            composer.load_text('yes')
            composer.focus()
            await pilot.press('enter')
            self.assertEqual([q['id'] for q in app.screen.questions], [number])
            await pilot.press('escape')
            self.assertEqual(composer.text, 'yes')
            self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (number,))['closed'])
            self.assertFalse(self.store.rows('SELECT * FROM lead_queue'))
            self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy','lead','','plan','running',0)")
            composer.load_text('private')
            composer.focus()
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (number,))['answer'], 'private')

    async def test_exact_database_option_with_unrelated_open_color_question(self):
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy','lead','','plan','running',0)")
        database = self.store.question('lead', 'Which database?', 'decision', options=['SQLite', 'Postgres'])
        color = self.store.question('lead', 'Which color should the header use?', 'decision')
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            composer.load_text('SQLite')
            composer.focus()
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (database,))['answer'], 'SQLite')
            self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (color,))['closed'])

    async def test_enter_sees_new_decision_and_preserves_ambiguous_database_reply(self):
        self.store.write('UPDATE inbox SET closed=1')
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy','lead','','plan','running',0)")
        first = self.store.question('lead', 'Use SQLite or Postgres for reports?', 'decision', options=['SQLite', 'Postgres'])
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            # Hold the last displayed snapshot while the ledger gains another decision.
            with patch.object(app, 'refreshing', True):
                second = self.store.question('lead', 'Which database should store events?', 'decision')
                self.assertNotIn(second, [q['id'] for q in app.state['questions']])
                composer = app.query_one(Composer)
                for reply in ('SQLite', 'Yes, SQLite', 'Use SQLite'):
                    composer.load_text(reply)
                    composer.focus()
                    await pilot.press('enter')
                    self.assertEqual([q['id'] for q in app.screen.questions], [first, second])
                    self.assertEqual(composer.text, reply)
                    self.assertFalse(self.store.rows('SELECT id FROM lead_queue'))
                    self.assertEqual(self.store.one('SELECT count(*) n FROM inbox WHERE closed IS NULL')['n'], 2)
                    if reply != 'Use SQLite':
                        await pilot.press('escape')
                await pilot.press('down', 'enter')
                await app.workers.wait_for_complete()
                self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (second,))['answer'], 'Use SQLite')
                self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (first,))['closed'])

    async def test_database_reply_waits_for_worker_question_destination(self):
        worker = self.store.one("SELECT inbox_id FROM lead_questions WHERE id='q-demo'")['inbox_id']
        for options in ([{'label': 'SQLite', 'value': 'sqlite-reports'}, 'Postgres'], []):
            self.store.write('DELETE FROM lead_queue')
            self.store.write("UPDATE lead_questions SET status='awaiting_user',response_run=NULL WHERE id='q-demo'")
            self.store.write('UPDATE inbox SET closed=NULL,answer=NULL WHERE id=?', (worker,))
            self.store.write('UPDATE inbox SET closed=1 WHERE id!=?', (worker,))
            self.store.write('UPDATE inbox SET question=? WHERE id=?', ('Choose a storage engine for events.', worker))
            reports = self.store.question('lead', 'Which database should reports use?', 'decision',
                                          options=options)
            app = OverseerApp(self.store, 'lead')
            async with app.run_test(size=(120, 42)) as pilot:
                await pilot.pause()
                composer = app.query_one(Composer)
                composer.load_text('SQLite')
                composer.focus()
                await pilot.press('enter')
                self.assertEqual([q['id'] for q in app.screen.questions], [worker, reports])
                self.assertEqual(composer.text, 'SQLite')
                self.assertFalse(self.store.rows('SELECT id FROM lead_queue'))
                self.assertEqual(self.store.one('SELECT count(*) n FROM inbox WHERE closed IS NULL')['n'], 2)
                await pilot.press('escape')
                self.assertEqual(composer.text, 'SQLite')
                await pilot.press('enter', 'enter')
                await app.workers.wait_for_complete()
                self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (worker,))['answer'], 'SQLite')
                self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (reports,))['closed'])
                queued = self.store.one('SELECT chat,prompt FROM lead_queue')
                self.assertEqual(queued['chat'], 'frontend')
                self.assertTrue(queued['prompt'].endswith('\nSQLite'))

    async def test_option_and_inline_alternative_preserve_draft_until_destination_chosen(self):
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy','lead','','plan','running',0)")
        options = [{'label': 'Small', 'value': 'report-small'}, 'Large']
        for report_question, preview_question, report_options in (
                ('Choose a size for the report.', 'Which size should the preview use?', options),
                ('Which size should the report use?', 'Choose a size for the preview.', options),
                ('Should the reports use Small or Large?', 'Which size should the preview use?', None)):
            self.store.write('UPDATE inbox SET closed=1')
            self.store.write('DELETE FROM lead_queue')
            report = self.store.question('lead', report_question, 'decision',
                                         options=report_options)
            preview = self.store.question('lead', preview_question, 'decision')
            app = OverseerApp(self.store, 'lead')
            async with app.run_test(size=(120, 42)) as pilot:
                await pilot.pause()
                composer = app.query_one(Composer)
                composer.load_text('Small')
                composer.focus()
                await pilot.press('enter')
                self.assertEqual([q['id'] for q in app.screen.questions], [report, preview])
                self.assertEqual(composer.text, 'Small')
                self.assertFalse(self.store.rows('SELECT id FROM lead_queue'))
                self.assertEqual(self.store.one('SELECT count(*) n FROM inbox WHERE closed IS NULL AND answer IS NULL')['n'], 2)
                await pilot.press('escape')
                self.assertEqual(composer.text, 'Small')
                await pilot.press('enter', 'down', 'enter')
                await app.workers.wait_for_complete()
                self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (preview,))['answer'], 'Small')
                self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (report,))['closed'])
                self.assertIn('Selected answer: Small', self.store.one('SELECT prompt FROM lead_queue')['prompt'])

    async def test_use_option_clarifies_before_recording_selected_value(self):
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy','lead','','plan','running',0)")
        reports = self.store.question('lead', 'Use SQLite or Postgres for reports?', 'decision',
                                      options=[{'label': 'SQLite', 'value': 'sqlite-reports'}])
        events = self.store.question('lead', 'Which database should store events?', 'decision')
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            composer.load_text('Use SQLite')
            composer.focus()
            await pilot.press('enter')
            self.assertEqual([q['id'] for q in app.screen.questions], [reports, events])
            self.assertEqual(composer.text, 'Use SQLite')
            self.assertEqual(self.store.one('SELECT count(*) n FROM inbox WHERE id IN (?,?) AND closed IS NULL',
                                            (reports, events))['n'], 2)
            self.assertFalse(self.store.rows('SELECT id FROM lead_queue'))
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (reports,))['answer'], 'sqlite-reports')
            self.assertIn('Selected answer: sqlite-reports', self.store.one('SELECT prompt FROM lead_queue')['prompt'])
            self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (events,))['closed'])

    async def test_number_can_answer_quantity_or_select_split_option(self):
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy','lead','','plan','running',0)")
        retries = self.store.question('lead', 'How many retries should we allow?', 'decision')
        version = self.store.question('lead', 'Which API version should the worker target?', 'decision')
        split = self.store.question('lead', 'Use separate feature PRs?', 'decision',
                                    options=['Keep one feature PR', 'Approve this split'])
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            composer.load_text('2')
            composer.focus()
            await pilot.press('enter')
            self.assertEqual([q['id'] for q in app.screen.questions], [retries, version, split])
            self.assertEqual(composer.text, '2')
            self.assertEqual(self.store.rows('SELECT id FROM inbox WHERE id IN (?,?,?) AND closed IS NULL ORDER BY id',
                                             (retries, version, split)), [{'id': retries}, {'id': version}, {'id': split}])
            self.assertFalse(self.store.rows('SELECT id FROM lead_queue'))
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (retries,))['answer'], '2')
            self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (split,))['closed'])

    async def test_split_clarification_identifies_both_proposals(self):
        from agent_orchestrator import commands
        from textual.widgets import OptionList
        for title in ('Dashboard search', 'Export reports'):
            self.store.question('lead', 'Use separate feature PRs?\n- ' + title + ': acceptance criteria', 'decision',
                                ['Approve this split'])
        reply = 'yes, sepereate prs'
        clarification = commands.execute(self.store, 'lead', reply)
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            composer.load_text(reply)
            composer.focus()
            await pilot.press('enter')
            options = app.screen.query_one(OptionList)
            for index, title in enumerate(('Dashboard search', 'Export reports')):
                self.assertIn(title, str(options.get_option_at_index(index).prompt))
                self.assertIn(title, clarification)
            self.assertEqual(composer.text, reply)

    async def test_status_inquiry_goes_to_lead_while_title_question_stays_open(self):
        from agent_orchestrator.textual_ui import ReplyDestination
        title = self.store.question('lead', 'What should the pull request title be?', 'decision')
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy','lead','','plan','running',0)")
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            composer.load_text('What is the progress?')
            composer.focus()
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            self.assertNotIsInstance(app.screen, ReplyDestination)
            self.assertEqual(self.store.one('SELECT prompt,kind FROM lead_queue'),
                             {'prompt': 'What is the progress?', 'kind': 'autoplan'})
            self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (title,))['closed'])
            composer.load_text('Prevent duplicate worker dispatch')
            composer.focus()
            await pilot.press('enter')
            self.assertEqual([q['id'] for q in app.screen.questions], [title])
            self.assertEqual(composer.text, 'Prevent duplicate worker dispatch')
            self.assertEqual(len(self.store.rows('SELECT id FROM lead_queue')), 1)

    async def test_work_request_can_be_a_pull_request_title(self):
        from textual.widgets import OptionList
        title = self.store.question('lead', 'What should the pull request title be?', 'decision')
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy','lead','','plan','running',0)")
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            draft = 'Prevent duplicate worker dispatch'
            composer.load_text(draft)
            composer.focus()
            await pilot.press('enter')
            self.assertEqual([q['id'] for q in app.screen.questions], [title])
            options = app.screen.query_one(OptionList)
            self.assertEqual(str(options.get_option_at_index(1).prompt), 'New message to Lead')
            self.assertEqual(composer.text, draft)
            self.assertFalse(self.store.rows('SELECT id FROM lead_queue'))
            self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (title,))['closed'])
            await pilot.press('escape')
            self.assertEqual(composer.text, draft)
            await pilot.press('enter', 'end', 'enter')
            await app.workers.wait_for_complete()
            self.assertEqual(self.store.one('SELECT prompt FROM lead_queue')['prompt'], draft)
            self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (title,))['closed'])
            composer.load_text(draft)
            composer.focus()
            await pilot.press('enter', 'enter')
            await app.workers.wait_for_complete()
            self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (title,))['answer'], draft)

    async def test_ambiguous_enter_can_send_original_as_new_message(self):
        self.store.question('lead', 'Should exports be public?', category='decision')
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy','lead','','plan','running',0)")
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            composer.load_text('yes')
            composer.focus()
            await pilot.press('enter', 'escape')
            self.assertEqual(composer.text, 'yes')
            await pilot.press('enter', 'end', 'enter')
            await app.workers.wait_for_complete()
            self.assertEqual(self.store.one('SELECT prompt,kind FROM lead_queue'), {'prompt': 'yes', 'kind': 'autoplan'})
            self.assertFalse(self.store.rows('SELECT id FROM inbox WHERE closed IS NOT NULL'))

    async def test_ordinary_enter_records_option_value_in_project_chat(self):
        number = self.store.question('lead', 'Which color?', category='decision',
                                     options=[{'label': 'Blue', 'value': 'midnight blue'}])
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy','lead','','plan','running',0)")
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 42)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            composer.load_text('blue')
            composer.focus()
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (number,))['answer'], 'midnight blue')
            self.assertIn('Which color?', self.store.one('SELECT prompt FROM lead_queue')['prompt'])
            self.assertTrue(any('Recorded answer: midnight blue' in m['text'] for m in self.store.transcript('lead')))
    async def test_activity_answer_by_keyboard_resolves_inbox_once(self):
        number = self.store.one("SELECT inbox_id FROM lead_questions WHERE id='q-demo'")['inbox_id']
        self.store.write("UPDATE runs SET status='finished' WHERE chat='frontend'")
        self.store.write("UPDATE inbox SET options=? WHERE id=?", ('[{"label":"Two columns","value":"2"},{"label":"One column","value":"1"}]', number))
        app = OverseerApp(self.store, 'lead')
        with patch('agent_orchestrator.engine.skills.resolve', return_value=Path(self.temp.name)), \
                patch('agent_orchestrator.engine.subprocess.Popen') as launch:
            launch.return_value.pid = 12345
            async with app.run_test(size=(120, 45)) as pilot:
                app.cards['frontend'].focus()
                await pilot.press('enter')
                selector = app.query_one('#agent-action', Select)
                selector.focus()
                await pilot.press('enter', 'down', 'enter')
                self.assertEqual(selector.value, ('answer', number))
                self.assertIn('Should archived projects', str(app.query_one('#agent-detail').render()))
                choices = app.query_one('#agent-option', Select)
                choices.value = '2'
                await pilot.pause()
                editor = app.query_one('#agent-composer', Composer)
                self.assertEqual(editor.text, '2')
                await pilot.press('enter', 'enter')
                await app.workers.wait_for_complete()
                await app.refresh_state()
                self.assertEqual(launch.call_count, 1)
                self.assertEqual(self.store.one("SELECT answer FROM inbox WHERE id=? AND closed IS NOT NULL", (number,))['answer'], '2')
                self.assertTrue(self.store.one("SELECT prompt FROM runs WHERE chat='frontend' AND status='running'")['prompt'].endswith('\n2'))
                self.assertEqual(self.store.one("SELECT status FROM lead_questions WHERE id='q-demo'")['status'], 'answered')
                self.assertNotIn(number, [item['id'] for item in app.state['questions']])
                self.assertEqual(selector.value, ('direction', None))
                app.query_one('#team-tabs', TabbedContent).active = 'questions-pane'
                await pilot.pause()
                self.assertNotIn('Should archived projects', ''.join(line.text for line in app.query_one('#questions').lines))

    async def test_activity_delivery_receipt_survives_action_changes_and_reopening(self):
        number = self.store.one("SELECT inbox_id FROM lead_questions WHERE id='q-demo'")['inbox_id']
        for action in ('direction', 'answer'):
            with self.subTest(action=action):
                self.store.write("UPDATE inbox SET closed=NULL,answer=NULL WHERE id=?", (number,))
                self.store.write("UPDATE lead_questions SET status='awaiting_user',response_run=NULL WHERE id='q-demo'")
                text = 'Keep only active projects'
                self.store.message('frontend', 'you', text)
                app = OverseerApp(self.store, 'frontend')
                async with app.run_test(size=(120, 45)) as pilot:
                    app.cards['frontend'].focus()
                    await pilot.press('enter')
                    selector = app.query_one('#agent-action', Select)
                    selector.value = (action, number if action == 'answer' else None)
                    await pilot.pause()
                    editor = app.query_one('#agent-composer', Composer)
                    editor.load_text(text)
                    editor.focus()
                    await pilot.press('enter')
                    await app.workers.wait_for_complete()
                    await app.refresh_state()
                    self.assertEqual(selector.value, ('direction', None))
                    self.assertIn('queued for', str(app.query_one('#agent-status').render()))
                    queued = self.store.one("SELECT * FROM lead_queue WHERE chat='frontend'")
                    self.store.message('frontend', 'you', queued['prompt'], delivery_queue=queued['id'] - 1)
                    self.store.write('DELETE FROM lead_queue WHERE id=?', (queued['id'],))
                    await app.refresh_state()
                    self.assertIn('delivery not confirmed', str(app.query_one('#agent-status').render()))
                    self.store.message('frontend', 'you', queued['prompt'], delivery_queue=queued['id'])
                    await app.refresh_state()
                    self.assertIn('Last message: delivered.', str(app.query_one('#agent-status').render()))
                    await pilot.press('escape')
                    app.cards['design'].focus()
                    await pilot.press('enter')
                    self.assertNotIn('Last message: delivered.', str(app.query_one('#agent-status').render()))
                reopened = OverseerApp(self.store, 'frontend')
                async with reopened.run_test(size=(120, 45)) as pilot:
                    reopened.cards['frontend'].focus()
                    await pilot.press('enter')
                    self.assertIn('Last message: delivered.', str(reopened.query_one('#agent-status').render()))

    async def test_queued_answer_reopens_with_saved_text_in_live_activity(self):
        from agent_orchestrator import lead_chat
        number = self.store.one("SELECT inbox_id FROM lead_questions WHERE id='q-demo'")['inbox_id']
        app = OverseerApp(self.store, 'frontend')
        async with app.run_test(size=(120, 45)) as pilot:
            app.cards['frontend'].focus()
            await pilot.press('enter')
            selector = app.query_one('#agent-action', Select)
            editor = app.query_one('#agent-composer', Composer)
            selector.value = ('answer', number)
            await pilot.pause()
            editor.load_text('Only active projects')
            editor.focus()
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            self.assertEqual(selector.value, ('direction', None))
            self.store.write("UPDATE runs SET status='finished' WHERE chat='frontend'")
            with patch('agent_orchestrator.engine.skills.resolve', side_effect=ValueError('missing skill')):
                lead_chat.pump(self.store)
            await app.refresh_state()
            selector.value = ('answer', number)
            await pilot.pause()
            self.assertEqual(editor.text, 'Only active projects')
            editor.load_text('Edited after failure')
            selector.value = ('direction', None)
            await pilot.pause()
            selector.value = ('answer', number)
            await pilot.pause()
            self.assertEqual(editor.text, 'Edited after failure')

    async def test_answer_reopened_between_polls_restores_text_and_failure_status(self):
        import threading
        from agent_orchestrator import commands, lead_chat
        number = self.store.one("SELECT inbox_id FROM lead_questions WHERE id='q-demo'")['inbox_id']
        app = OverseerApp(self.store, 'frontend')
        started, release = threading.Event(), threading.Event()

        def deliver(root, chat, text, target):
            started.set()
            if not release.wait(5):
                raise RuntimeError('Timed out waiting for editor')
            store = Store(root)
            try:
                project, item, action = target
                commands.activity(store, project, chat, item, action, text)
                with store.db:
                    lead_chat.fail_queued(store, store.one('SELECT * FROM lead_queue'), 'provider unavailable')
                return 'Decision sent to the worker.'
            finally:
                store.close()

        with patch('agent_orchestrator.textual_ui.background', side_effect=deliver):
            async with app.run_test(size=(120, 45)) as pilot:
                app.cards['frontend'].focus()
                await pilot.press('enter')
                selector = app.query_one('#agent-action', Select)
                selector.value = ('answer', number)
                await pilot.pause()
                editor = app.query_one('#agent-composer', Composer)
                for newer in ('', 'My newer edit'):
                    started.clear()
                    release.clear()
                    editor.load_text('Saved reply')
                    editor.focus()
                    await pilot.press('enter')
                    self.assertTrue(started.is_set())
                    if newer:
                        editor.load_text(newer)
                    release.set()
                    await app.workers.wait_for_complete()
                    await app.refresh_state()
                    self.assertEqual(selector.value, ('answer', number))
                    self.assertEqual(editor.text, newer or 'Saved reply')
                    self.assertIn('delivery failed', str(app.query_one('#agent-status').render()))

    async def test_resolved_answer_keeps_draft_until_user_chooses_an_action(self):
        number = self.store.one("SELECT inbox_id FROM lead_questions WHERE id='q-demo'")['inbox_id']
        app = OverseerApp(self.store, 'frontend')
        with patch('agent_orchestrator.textual_ui.background') as send:
            async with app.run_test(size=(120, 45)) as pilot:
                app.cards['frontend'].focus()
                await pilot.press('enter')
                app.query_one('#agent-action', Select).value = ('answer', number)
                await pilot.pause()
                editor = app.query_one('#agent-composer', Composer)
                editor.load_text('Keep this answer')
                self.store.write("UPDATE inbox SET closed=123 WHERE id=?", (number,))
                await app.refresh_state()
                editor.focus()
                await pilot.press('enter')
                self.assertTrue(app.query_one('#agent-send').disabled)
                self.assertIn('Choose how to use your draft', str(app.query_one('#agent-status').render()))
                self.assertEqual(editor.text, 'Keep this answer')
                send.assert_not_called()

    async def test_activity_failure_and_draft_follow_recipient(self):
        app = OverseerApp(self.store, 'lead')
        with patch('agent_orchestrator.textual_ui.background', side_effect=ValueError('stale item')) as send:
            async with app.run_test(size=(140, 50)) as pilot:
                await pilot.click(app.cards['design'])
                editor = app.query_one('#agent-composer', Composer)
                editor.focus()
                editor.load_text('Keep keyboard access')
                await pilot.press('enter')
                await app.workers.wait_for_complete()
                send.assert_called_once_with(app.root, 'design', 'Keep keyboard access', ('p-demo', None, 'direction'))
                self.assertIn('stale item', str(app.query_one('#agent-status').render()))
                await pilot.press('escape')
                await pilot.click(app.cards['frontend'])
                self.assertEqual(editor.text, '')
                self.assertNotIn('stale item', str(app.query_one('#agent-status').render()))
                await pilot.press('escape')
                await pilot.click(app.cards['design'])
                self.assertEqual(editor.text, 'Keep keyboard access')
                self.assertIn('stale item', str(app.query_one('#agent-status').render()))

    async def test_switch_project_while_busy_worker_direction_is_being_saved(self):
        import threading
        from agent_orchestrator import engine
        from agent_orchestrator.tui import background
        other = engine.project(self.store, Path(self.temp.name))
        other_lead = self.store.chats(other['id'])[0]['id']
        started, release = threading.Event(), threading.Event()

        def delayed(*args):
            started.set()
            if not release.wait(5):
                raise RuntimeError('Test timed out waiting for navigation')
            return background(*args)

        app = OverseerApp(self.store, 'lead')
        with patch('agent_orchestrator.textual_ui.background', side_effect=delayed):
            async with app.run_test(size=(140, 50)) as pilot:
                await pilot.click(app.cards['frontend'])
                editor = app.query_one('#agent-composer', Composer)
                editor.focus()
                editor.load_text('Apply after this turn')
                await pilot.press('enter')
                self.assertTrue(started.is_set())
                await pilot.press('escape')
                app.cards[other_lead].focus()
                await pilot.press('enter')
                self.assertEqual(app.lead_id, other_lead)
                release.set()
                await app.workers.wait_for_complete()
                self.assertEqual(self.store.rows('SELECT chat,prompt FROM lead_queue'),
                                 [{'chat': 'frontend', 'prompt': 'Apply after this turn'}])
                self.assertEqual(app.query_one('#composer', Composer).text, '')
                await pilot.press('escape')
                app.cards['frontend'].focus()
                await pilot.press('enter')
                self.assertIn('1 queued', str(app.query_one('#agent-status').render()))
                self.assertEqual(editor.text, '')

    async def test_clear_cutoff_updates_view_without_deleting_history(self):
        from agent_orchestrator.lead_chat import clear
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            before = self.store.transcript('lead')
            clear(self.store, 'lead')
            await app.refresh_state()
            self.assertEqual(app.messages['lead'], [])
            self.assertEqual(self.store.transcript('lead'), before)
            self.store.message('lead', 'agent', 'After clearing')
            await app.refresh_state()
            self.assertEqual([m['text'] for m in app.messages['lead']], ['After clearing'])

    async def test_failed_decision_send_restores_its_answer_draft(self):
        number = self.store.one("SELECT inbox_id FROM lead_questions WHERE id='q-demo'")['inbox_id']
        app = OverseerApp(self.store, 'lead')
        with patch('agent_orchestrator.textual_ui.background', side_effect=ValueError('Decision was already answered')):
            async with app.run_test(size=(140, 50)) as pilot:
                await pilot.pause()
                app.query_one('#decision-select', Select).value = number
                await pilot.pause()
                composer = app.query_one(Composer)
                composer.load_text('My intended answer')
                composer.focus()
                await pilot.press('enter')
                await app.workers.wait_for_complete()
                self.assertEqual(composer.text, 'My intended answer')

    async def test_new_output_updates_without_losing_draft(self):
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(80, 40)) as pilot:
            await pilot.pause()
            self.assertTrue(app.has_class('narrow'))
            app.query_one(Composer).load_text('draft')
            self.store.message('lead', 'agent', 'Fresh response')
            await app.refresh_state()
            self.assertEqual(app.messages['lead'][-1]['text'], 'Fresh response')
            self.assertEqual(app.query_one(Composer).text, 'draft')

    async def test_project_switch_restores_drafts(self):
        self.store.write('INSERT INTO projects VALUES(?,?,?)', ('other', '/example/other', 'other'))
        self.store.write("INSERT INTO chats(id,project,name,role,skill,skill_path,cwd,created,updated) VALUES(?,?,?,?,?,?,?,?,?)", ('other-lead', 'other', 'Lead', 'lead', 'find-skills', '', '/example/other', 1, 1))
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            composer.load_text('first draft')
            await app.open_agent(AgentCard.Open('other-lead'))
            self.assertEqual(composer.text, '')
            composer.load_text('second draft')
            await app.open_agent(AgentCard.Open('lead'))
            self.assertEqual(composer.text, 'first draft')

    async def test_slow_ledger_read_does_not_block_editor(self):
        import threading
        from agent_orchestrator.textual_ui import read_state
        release = threading.Event()
        def slow_read(*args):
            release.wait(3)
            return read_state(*args)
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            with patch('agent_orchestrator.textual_ui.read_state', side_effect=slow_read):
                pending = asyncio.create_task(app.refresh_state())
                await asyncio.sleep(.05)
                try:
                    await pilot.press('s', 't', 'i', 'l', 'l', 'space', 't', 'y', 'p', 'i', 'n', 'g')
                    self.assertEqual(app.query_one(Composer).text, 'still typing')
                    self.assertFalse(pending.done())
                finally:
                    release.set()
                    await pending

    async def test_hidden_activity_wraps_at_visible_width_on_open_and_resize(self):
        marker = 'Readable activity has complete words and wraps across the panel. '
        self.store.message('frontend', 'agent', marker * 12)
        app = OverseerApp(self.store, 'frontend', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            log = app.query_one('#agent-log', RichLog)
            self.assertNotIn('agent-log', app.rendered)
            await pilot.click(app.cards['frontend'])
            await pilot.pause()
            self.assertTrue(any('Readable activity' in line.text for line in log.lines))
            self.assertTrue(all(line.cell_length <= log.scrollable_content_region.width for line in log.lines))
            await pilot.click('#back')
            self.store.message('frontend', 'agent', 'New hidden message must stay readable when reopened.')
            await app.refresh_state()
            await pilot.click('#--content-tab-activity')
            await pilot.pause()
            self.assertTrue(any('New hidden message' in line.text for line in log.lines))
            await pilot.resize_terminal(100, 35)
            await pilot.pause()
            await app.refresh_state()
            self.assertTrue(any('New hidden message' in line.text for line in log.lines))
            self.assertTrue(all(line.cell_length <= log.scrollable_content_region.width for line in log.lines))

    async def test_tree_connectors_follow_workers_and_nested_reviews(self):
        from agent_orchestrator.textual_ui import BranchLines, branch_paths
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            paths = branch_paths(app.state['chats'])
            self.assertEqual(paths['lead'], ())
            self.assertEqual(paths['frontend'], (True,))
            self.assertEqual(paths['design'], (False,))
            self.assertEqual(paths['qa'], (False, False))
            rails = list(app.query(BranchLines))
            self.assertIn('├──', rails[1].render().plain)
            self.assertIn('└──', rails[2].render().plain)
            self.assertEqual(rails[3].size.width, 6)
            self.assertGreaterEqual(rails[1].size.height, app.cards['frontend'].size.height)

    def test_terminal_color_codes_are_removed_without_changing_words(self):
        from agent_orchestrator.tui import clean
        self.assertEqual(clean('\x1b[38;5;248mProgress\x1b[0m\nNext'), 'Progress\nNext')
        self.assertEqual(clean('\x1b]0;window title\x07Hello'), 'Hello')

    async def test_outgoing_messages_have_distinct_panels_and_correct_sender(self):
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            main = app.query_one('#chat', RichLog)
            text = '\n'.join(line.text for line in main.lines)
            self.assertIn('You → Lead', text)
            self.assertIn('Lead replies', text)
            self.assertIn('╭', text)
            self.assertTrue(any(segment.style and segment.style.bgcolor for line in main.lines for segment in line))
            await pilot.click(app.cards['frontend'])
            log = app.query_one('#agent-log', RichLog)
            await wait_for_log_row(pilot, log, 'Instructions → Build project navigation')
            activity = '\n'.join(line.text for line in log.lines)
            self.assertNotIn('You →', activity)

    async def test_drag_select_and_copy_in_both_conversations(self):
        self.store.message('lead', 'agent', 'COPY this Lead response.')
        self.store.message('frontend', 'agent', 'COPY this worker response.')
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            async def refresh_after_poll():
                while app.refreshing:
                    await pilot.pause()
                await app.refresh_state()

            for selector in ('#chat', '#agent-log'):
                if selector == '#agent-log':
                    app.screen.clear_selection()
                    await pilot.click(app.cards['frontend'])
                    await pilot.pause()
                log = app.query_one(selector, RichLog)

                row = await wait_for_log_row(pilot, log, 'COPY this')
                log.scroll_to(y=row, animate=False)
                await pilot.pause()
                y = row - int(log.scroll_y) + log.styles.padding.top
                x = log.styles.padding.left
                await pilot.mouse_down(log, offset=(x, y))
                await pilot.hover(log, offset=(x + 3, y))
                await pilot.mouse_up(log, offset=(x + 3, y))
                await pilot.pause()
                self.assertEqual(app.screen.get_selected_text(), 'COPY')
                self.assertIsNotNone(log.text_selection)
                with patch.object(app, 'copy_to_clipboard') as copy:
                    await pilot.press('ctrl+c')
                    copy.assert_called_once_with('COPY')
                before = [line.text for line in log.lines]
                self.store.message('lead' if selector == '#chat' else 'frontend', 'agent', 'New output during selection')
                await asyncio.wait_for(refresh_after_poll(), timeout=3)
                self.assertEqual([line.text for line in log.lines], before)
                app.screen.clear_selection()
                await asyncio.wait_for(refresh_after_poll(), timeout=3)
                self.assertTrue(any('New output during selection' in line.text for line in log.lines))

    async def test_native_macos_copy_passes_exact_text_without_touching_clipboard(self):
        from unittest.mock import AsyncMock
        process = AsyncMock()
        process.returncode = 0
        app = OverseerApp(self.store, 'lead', demo=True)
        with patch('asyncio.create_subprocess_exec', new=AsyncMock(return_value=process)) as spawn:
            await app.copy_on_macos('Selected text\n第二行')
        spawn.assert_called_once_with('/usr/bin/pbcopy', stdin=asyncio.subprocess.PIPE)
        process.communicate.assert_awaited_once_with('Selected text\n第二行'.encode('utf-8'))
