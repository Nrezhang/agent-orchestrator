"""Real widget interactions against disposable ledgers; no live providers."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from textual.widgets import TabbedContent, RichLog, Select
from agent_orchestrator import demo
from agent_orchestrator.store import Store
from agent_orchestrator.textual_ui import AgentCard, OverseerApp, Composer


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

    async def test_status_labels_and_colors_follow_the_ledger_and_selection(self):
        from textual.style import Style

        self.store.write("UPDATE chats SET status='finished' WHERE id='qa'")
        with patch.dict(os.environ):
            os.environ.pop('NO_COLOR', None)
            app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 50)) as pilot:
            async def check(chat, label, color):
                card = app.cards[chat]
                expected = Style.from_rich_style(app.console.get_style(color), app.ansi_theme)

                def check_label(widget):
                    rendered = widget.render()
                    offset = rendered.plain.index(label)
                    self.assertEqual(rendered.get_style_at_offset(offset), expected)
                check_label(card)
                await app.open_agent(AgentCard.Open(chat))
                await pilot.pause()
                heading = app.query_one('#agent-name')
                check_label(heading)
                self.assertEqual('The agent has ended its current turn.' in heading.render().plain,
                                 label == 'Turn finished')
                app.action_all_agents()
                self.assertTrue(card.has_class('selected'))
                await pilot.pause()
                card.focus()
                await pilot.pause()
                self.assertIs(app.focused, card)
                # The status occupies the second content line of the selected card.
                x, y = card.content_region.offset
                cells = app.screen._compositor.render_strips()[y + 1].crop(x, x + len(label))
                self.assertEqual(cells.text, label)
                for segment in cells:
                    self.assertEqual(segment.style.color.get_truecolor(app.ansi_theme),
                                     expected.rich_style.color.get_truecolor(app.ansi_theme))
                    self.assertNotEqual(segment.style.color, segment.style.bgcolor)
                    self.assertFalse(segment.style.conceal)

            await check('lead', 'Ready', 'default')
            await check('frontend', 'Working', 'bright_blue')
            await check('design', 'Awaiting review', 'orange1')
            await check('qa', 'Turn finished', 'green')
            self.store.write("INSERT INTO reviews(task,chat,verdict,revision,fingerprint,ts) "
                             "VALUES('t-design','qa','fail','rev','snapshot',1)")
            await app.refresh_state()
            await check('qa', 'Changes needed', 'red')
            self.store.write("UPDATE tasks SET status='verified' WHERE id='t-design'")
            await app.refresh_state()
            await check('design', 'Verified (recorded)', 'light_sea_green')

    async def test_status_labels_remain_visible_without_color(self):
        self.store.write("UPDATE chats SET status='finished' WHERE id='qa'")
        with patch.dict(os.environ, {'NO_COLOR': '1'}):
            app = OverseerApp(self.store, 'lead', demo=True)
            async with app.run_test(size=(140, 50)) as pilot:
                self.assertTrue(app.no_color)

                async def check(chat, label):
                    await app.open_agent(AgentCard.Open(chat))
                    await pilot.pause()
                    self.assertIn(label, app.query_one('#agent-name').render().plain)
                    app.action_all_agents()
                    card = app.cards[chat]
                    card.focus()
                    await pilot.pause()
                    self.assertTrue(card.has_class('selected'))
                    x, y = card.content_region.offset
                    cells = app.screen._compositor.render_strips()[y + 1].crop(x, x + len(label))
                    self.assertEqual(cells.text, label)

                await check('lead', 'Ready')
                await check('frontend', 'Working')
                await check('design', 'Awaiting review')
                await check('qa', 'Turn finished')
                self.store.write("UPDATE tasks SET status='verified' WHERE id='t-design'")
                await app.refresh_state()
                await check('design', 'Verified (recorded)')

    async def test_retiring_linked_standalone_task_selects_its_lead_and_keeps_draft(self):
        from agent_orchestrator import commands, engine, features
        other = Path(self.temp.name) / 'aaa'
        other.mkdir()
        other_project = engine.project(self.store, other)
        url = 'https://github.com/test/repo/pull/3'
        legacy = 'https://github.com/Test/REPO/pull/3/#issuecomment-123'
        commands.execute(self.store, 'lead', '/link t-design ' + legacy)
        self.assertEqual(self.store.task('t-design')['pr'], url)
        self.store.write("UPDATE tasks SET pr=? WHERE chat='design'", (legacy,))
        app = OverseerApp(self.store, 'qa', demo=True)
        async with app.run_test() as pilot:
            await pilot.pause()
            editor = app.query_one(Composer)
            editor.load_text('draft for launchpad')
            with patch.object(features, 'gh', return_value='{"state":"MERGED"}') as lookup:
                features.refresh_pr(self.store, self.store.task('t-design')['pr'])
                lookup.assert_called_once_with(self.store.root, 'pr', 'view', url, '--json', 'state,mergeCommit')
                features.refresh_pr(self.store, url)
                self.assertEqual(lookup.call_count, 1)
            await app.refresh_state()
            self.assertEqual(app.selected, 'lead')
            self.assertEqual(app.lead_id, 'lead')
            self.assertEqual(editor.text, 'draft for launchpad')
            self.assertNotIn('design', app.cards)
            self.assertNotIn('qa', app.cards)
            reminder = next(item for item in app.state['questions'] if item['kind'] == 'verification')
            self.assertEqual(reminder['task'], 't-design')
            selector = app.query_one('#project-select', Select)
            selector.value = other_project['id']
            await pilot.pause()
            await app.workers.wait_for_complete()
            self.assertEqual(list(app.cards), [app.lead_id])
            self.assertNotEqual(app.lead_id, 'lead')
            self.assertEqual(app.state['questions'], [])
            selector.value = 'p-demo'
            await pilot.pause()
            await app.workers.wait_for_complete()
            self.assertEqual(list(app.cards), ['lead', 'frontend'])
            self.assertEqual(editor.text, 'draft for launchpad')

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

    async def test_chat_skills_on_cards_and_in_activity(self):
        def visible_text(widget):
            return ''.join(widget.render_line(y).text.strip() for y in range(widget.size.height))

        self.store.write("UPDATE chats SET skill='textual-tui' WHERE id='design'")
        self.store.write("UPDATE chats SET skill='find-bugs' WHERE id='qa'")
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(48, 60)) as pilot:
            await pilot.pause()
            heading = app.query_one('#agent-name')
            for chat_id, name, skill in [('design', 'Design the workspace', 'textual-tui'),
                                         ('qa', 'Review keyboard access', 'find-bugs')]:
                card = app.cards[chat_id]
                self.assertIn('Skill: ' + skill, visible_text(card))
                card.focus()
                await pilot.press('enter')
                self.assertEqual(app.query_one('#team-tabs').active, 'activity')
                self.assertEqual(heading.render().plain.splitlines()[0], f'{name} · Skill: {skill}')
                await pilot.press('escape')

            long_skill = 'accessibility-' * 6 + 'review'
            for skill in (long_skill, ''):
                self.store.write("UPDATE chats SET skill=? WHERE id='qa'", (skill,))
                await app.refresh_state()
                await pilot.pause()
                expected = skill or 'No skill assigned'
                self.assertIn(expected, visible_text(card))
                card.focus()
                await pilot.press('enter')
                self.assertIn(expected, visible_text(heading))
                await pilot.press('escape')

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

    async def test_typing_immediately_after_enter_starts_next_draft(self):
        from textual.events import Key

        app = OverseerApp(self.store, 'frontend')
        with patch('agent_orchestrator.textual_ui.background') as send:
            async with app.run_test() as pilot:
                composer = app.query_one(Composer)
                composer.load_text('first')
                composer.post_message(Key('enter', None))
                composer.post_message(Key('n', 'n'))
                await pilot.pause()
                await app.workers.wait_for_complete()
                send.assert_called_once_with(app.root, 'lead', 'first', [])
                self.assertEqual(composer.text, 'n')

    async def test_send_targets_lead_and_does_not_block_typing(self):
        import threading
        started, release = threading.Event(), threading.Event()
        def send(root, target, text, images):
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
                app.query_one('#decision-option', Select).value = 'Keep archived projects hidden'
                await pilot.pause()
                self.assertEqual(composer.text, 'Keep archived projects hidden')
                await pilot.press('enter')
                await app.workers.wait_for_complete()
                send.assert_called_once_with(app.root, 'lead', f'/answer {number} Keep archived projects hidden', [])
                app.query_one('#decision-select', Select).value = 0
                await pilot.pause()
                self.assertEqual(composer.text, 'New unrelated feature')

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

    async def test_project_selector_scopes_team_conversations_decisions_and_drafts(self):
        self.store.write('INSERT INTO projects VALUES(?,?,?)', ('other', '/example/[blue]demo', '[blue]demo'))
        self.store.write("""INSERT INTO chats(id,project,name,role,skill,skill_path,cwd,created,updated)
                            VALUES('other-lead','other','Lead','lead','find-skills','','/example/alpha',1,1)""")
        self.store.message('other-lead', 'agent', 'Alpha conversation')
        number = self.store.question('other-lead', 'Alpha decision?', category='decision')
        app = OverseerApp(self.store, 'frontend')
        with patch('agent_orchestrator.textual_ui.background') as send:
            async with app.run_test(size=(140, 52)) as pilot:
                await pilot.pause()
                project = app.query_one('#project-select', Select)
                composer = app.query_one(Composer)
                self.assertEqual((project.value, app.selected), ('p-demo', 'frontend'))
                self.assertEqual(list(app.cards), ['lead', 'frontend', 'design', 'qa'])
                self.assertEqual(app.state['chats'][-1]['graph_parent'], 'design')
                self.assertIn('1 working', str(app.query_one('#heading').render()))
                composer.load_text('Launchpad draft')
                app.cards['qa'].focus()
                await pilot.press('enter')
                await wait_for_log_row(pilot, app.query_one('#agent-log'), 'Reviewing the design')
                self.assertEqual((app.selected, app.lead_id), ('qa', 'lead'))
                self.assertEqual(composer.text, 'Launchpad draft')
                decision = app.pending_decisions()[0]['id']
                app.query_one('#decision-select', Select).value = decision
                await pilot.pause()
                composer.load_text('Launchpad answer')
                await pilot.click(project)
                await pilot.press('up', 'enter')
                self.assertEqual((project.value, app.selected, app.lead_id), ('other', 'other-lead', 'other-lead'))
                self.assertEqual(project.query_one('#label').render().plain, '[blue]demo')
                self.assertEqual(list(app.cards), ['other-lead'])
                self.assertIn('0 working', str(app.query_one('#heading').render()))
                self.assertIn('All projects · In 12,400', str(app.query_one('#usage').render()))
                self.assertEqual(composer.text, '')
                for log in ('#chat', '#agent-log'):
                    await wait_for_log_row(pilot, app.query_one(log), 'Alpha conversation')
                await pilot.click('#--content-tab-questions-pane')
                inbox = app.query_one('#questions')
                await wait_for_log_row(pilot, inbox, 'Alpha decision?')
                self.assertNotIn('archived', ' '.join(line.text for line in inbox.lines))
                app.query_one('#decision-select', Select).value = number
                await pilot.pause()
                composer.load_text('Alpha answer')
                await pilot.click('#send')
                await app.workers.wait_for_complete()
                send.assert_called_once_with(app.root, 'other-lead', f'/answer {number} Alpha answer', [])
                project.focus()
                await pilot.press('enter', 'down', 'enter')
                self.assertEqual((app.selected, app.lead_id), ('lead', 'lead'))
                self.assertEqual(composer.text, 'Launchpad draft')
                await wait_for_log_row(pilot, inbox, 'archived')
                self.assertNotIn('Alpha decision', ' '.join(line.text for line in inbox.lines))
                app.query_one('#decision-select', Select).value = decision
                await pilot.pause()
                self.assertEqual(composer.text, 'Launchpad answer')

    def delayed_other_project(self):
        import threading
        from agent_orchestrator.textual_ui import read_state

        self.store.write("INSERT INTO projects VALUES('other','/example/other','other')")
        self.store.write("""INSERT INTO chats(id,project,name,role,skill,skill_path,cwd,created,updated)
                            VALUES('other-lead','other','Lead','lead','find-skills','','/example/other',1,1)""")
        reading, release = threading.Event(), threading.Event()

        def delayed_read(root, selected, revisions, project):
            if project == 'other':
                reading.set()
                release.wait()
            return read_state(root, selected, revisions, project)

        return reading, release, delayed_read

    async def test_switch_back_before_read_finishes_resets_decision_recipient(self):
        reading, release, delayed_read = self.delayed_other_project()
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 45)) as pilot:
            project = app.query_one('#project-select', Select)
            decision = app.query_one('#decision-select', Select)
            composer = app.query_one(Composer)
            number = app.pending_decisions()[0]['id']
            composer.load_text('Message for Lead')
            decision.value = number
            await pilot.pause()
            composer.load_text('Answer to decision')
            with patch('agent_orchestrator.textual_ui.read_state', side_effect=delayed_read):
                project.value = 'other'
                try:
                    self.assertTrue(await asyncio.to_thread(reading.wait, 3))
                    project.value = 'p-demo'
                    await pilot.pause()
                    self.assertEqual(app.pending_project, 'p-demo')
                finally:
                    release.set()
                await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual((app.selected, decision.value), ('lead', 0))
            self.assertEqual(composer.text, 'Message for Lead')
            with patch('agent_orchestrator.textual_ui.background') as send:
                await pilot.click('#send')
                await app.workers.wait_for_complete()
                send.assert_called_once_with(app.root, 'lead', 'Message for Lead', [])
            decision.value = number
            await pilot.pause()
            self.assertEqual(composer.text, 'Answer to decision')

    async def test_typing_and_sending_during_switch_preserve_both_drafts(self):
        from textual.events import MouseDown, MouseUp, Paste
        reading, release, delayed_read = self.delayed_other_project()
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 45)) as pilot:
            project = app.query_one('#project-select', Select)
            composer = app.query_one(Composer)
            project.value = 'other'
            await pilot.pause()
            composer.load_text('Destination draft')
            project.value = 'p-demo'
            await pilot.pause()
            composer.load_text('Source ')
            await pilot.press('ctrl+l', 'end', *'draft', 'shift+enter', 'ctrl+z')
            self.assertEqual(composer.text, 'Source draft')
            with patch('agent_orchestrator.textual_ui.background') as send:
                with patch('agent_orchestrator.textual_ui.read_state', side_effect=delayed_read):
                    project.value = 'other'
                    try:
                        self.assertTrue(await asyncio.to_thread(reading.wait, 3))
                        self.assertEqual(composer.text, 'Source draft')
                        project.focus()
                        await pilot.press('ctrl+l', 'ctrl+z')
                        self.assertEqual(composer.text, 'Source draft')
                        await pilot.press('ctrl+y')
                        self.assertEqual(composer.text, 'Source draft')
                        await pilot.press('x', 'shift+enter')
                        self.assertIs(app.focused, composer)
                        composer.post_message(Paste('pasted during switch'))
                        await pilot.pause()
                        self.assertEqual(composer.text, 'Source draft')
                        composer.action_send()
                        button = app.query_one('#send')
                        x, y = button.region.offset + (1, 1)
                        for mouse_event in (MouseDown, MouseUp):
                            app.post_message(mouse_event(None, x, y, 0, 0, 1, False, False, False))
                        await asyncio.wait_for(pilot.pause(), timeout=2)
                        self.assertIs(app.focused, button)
                        self.assertEqual(composer.text, 'Source draft')
                        send.assert_not_called()
                    finally:
                        release.set()
                    await pilot.pause()
                await app.workers.wait_for_complete()
                send.assert_not_called()
                self.assertEqual(composer.text, 'Destination draft')
                await pilot.press('ctrl+l', 'end', 'x')
                self.assertEqual(composer.text, 'Destination draftx')
                await pilot.click('#send')
                await app.workers.wait_for_complete()
                send.assert_called_once_with(app.root, 'other-lead', 'Destination draftx', [])
                project.value = 'p-demo'
                await pilot.pause()
                self.assertEqual(composer.text, 'Source draft')

    async def test_pending_read_and_failed_send_stay_with_their_project(self):
        import threading
        from agent_orchestrator.textual_ui import read_state

        self.store.write("INSERT INTO projects VALUES('other','/example/other','other')")
        self.store.write("""INSERT INTO chats(id,project,name,role,skill,skill_path,cwd,created,updated)
                            VALUES('other-lead','other','Lead','lead','find-skills','','/example/other',1,1)""")
        reading, release_read = threading.Event(), threading.Event()
        sending, release_send = threading.Event(), threading.Event()

        def slow_read(*args):
            state = read_state(*args)
            reading.set()
            release_read.wait(5)
            return state

        def failed_send(*args):
            sending.set()
            release_send.wait(5)
            raise ValueError('Old project send failed')

        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            project = app.query_one('#project-select', Select)
            with patch('agent_orchestrator.textual_ui.background', side_effect=failed_send) as send:
                composer.load_text('Launchpad message')
                composer.action_send()
                self.assertTrue(await asyncio.to_thread(sending.wait, 3))
                composer.load_text('Launchpad follow-up')
                with patch('agent_orchestrator.textual_ui.read_state', side_effect=slow_read):
                    pending = asyncio.create_task(app.refresh_state())
                    try:
                        self.assertTrue(await asyncio.to_thread(reading.wait, 3))
                        project.value = 'other'
                        async def wait_for_switch():
                            while app.project_id != 'other':
                                await asyncio.sleep(.01)
                        await asyncio.wait_for(wait_for_switch(), timeout=3)
                    finally:
                        release_read.set()
                        await pending
                await pilot.pause()
                self.assertEqual(app.lead_id, 'other-lead')
                composer.load_text('Other draft')
                release_send.set()
                await app.workers.wait_for_complete()
                self.assertEqual(composer.text, 'Other draft')
                self.assertNotIn('Old project send failed', str(app.query_one('#notice').render()))
                project.value = 'p-demo'
                composer.action_send()  # The selector changed before its snapshot was loaded.
                await pilot.pause()
                send.assert_called_once_with(app.root, 'lead', 'Launchpad message', [])
                self.assertEqual(composer.text, 'Launchpad follow-up')
                self.assertTrue(app.query_one('#retry').display)
                send.side_effect = None
                await pilot.click('#retry')
                await app.workers.wait_for_complete()
                self.assertEqual(send.call_count, 2)
                send.assert_called_with(app.root, 'lead', 'Launchpad message', [])
                self.assertFalse(app.query_one('#retry').display)
                self.assertEqual(composer.text, 'Launchpad follow-up')

    async def test_image_drops_removal_project_drafts_and_unreadable_send(self):
        from textual.events import Paste
        from textual.widgets import OptionList
        import shlex

        self.store.write('INSERT INTO projects VALUES(?,?,?)', ('other', '/example/other', 'other'))
        self.store.write("INSERT INTO chats(id,project,name,role,skill,skill_path,cwd,created,updated) VALUES(?,?,?,?,?,?,?,?,?)",
                         ('other-lead', 'other', 'Lead', 'lead', '', '', '/example/other', 1, 1))
        app = OverseerApp(self.store, 'lead')
        first = Path(self.temp.name) / 'first image.png'
        missing = Path(self.temp.name) / 'missing image.jpg'
        first.write_bytes(b'\x89PNG\r\n\x1a\n')
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            composer.post_message(Paste('ordinary text\n' + first.as_uri()))
            composer.post_message(Paste(shlex.quote(str(first)) + ' ' + missing.as_uri()))
            await pilot.pause()
            original = 'ordinary text\n' + first.as_uri()
            self.assertEqual(composer.text, original)
            options = app.query_one('#images', OptionList)
            self.assertEqual([str(options.get_option_at_index(i).prompt) for i in range(2)],
                             ['Remove · first image.png', 'Remove · missing image.jpg'])
            options.focus()
            await pilot.press('enter')
            self.assertEqual(app.pending_images(), [missing])
            app.query_one('#project-select', Select).value = 'other'
            await pilot.pause()
            self.assertEqual(app.pending_images(), [])
            composer.post_message(Paste(str(first).replace(' ', r'\ ')))
            await pilot.pause()
            self.assertEqual(app.pending_images(), [first])
            app.query_one('#project-select', Select).value = 'p-demo'
            await pilot.pause()
            self.assertEqual(app.pending_images(), [missing])
            composer.focus()
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            self.assertIn('Could not send', str(app.query_one('#notice').render()))
            self.assertEqual(composer.text, original)
            self.assertEqual(app.pending_images(), [missing])
            self.assertEqual(self.store.rows('SELECT id FROM lead_queue'), [])

    async def test_image_filenames_and_errors_render_without_terminal_controls(self):
        from textual.events import Paste
        from textual.widgets import OptionList, Static

        image = Path(self.temp.name) / '\x1b[31mscreen\x1b[0m\x07.png'
        app = OverseerApp(self.store, 'lead')
        with patch('agent_orchestrator.textual_ui.background',
                   side_effect=ValueError('Unreadable image: ' + image.name)) as send:
            async with app.run_test(size=(140, 45)) as pilot:
                await pilot.pause()
                composer = app.query_one(Composer)
                composer.load_text('Use this screenshot as the layout reference')
                composer.post_message(Paste(image.as_uri()))
                await pilot.pause()
                options = app.query_one('#images', OptionList)
                self.assertEqual(str(options.get_option_at_index(0).prompt), 'Remove · screen .png')
                rows = '\n'.join(options.render_line(y).text for y in range(options.size.height))
                self.assertIn('Remove · screen .png', rows)
                self.assertNotIn('\x1b', rows)
                self.assertNotIn('\x07', rows)
                await pilot.press('enter')
                await app.workers.wait_for_complete()
                await pilot.pause()
                send.assert_called_once_with(app.root, 'lead',
                                             'Use this screenshot as the layout reference', [image])
                notice = app.query_one('#notice', Static)
                self.assertEqual(str(notice.render()), 'Could not send: Unreadable image: screen .png')
                rows = '\n'.join(notice.render_line(y).text for y in range(notice.size.height))
                self.assertIn('Unreadable image: screen .png', rows)
                self.assertNotIn('\x1b', rows)
                self.assertNotIn('\x07', rows)
                self.assertEqual(app.pending_images(), [image])
                self.assertEqual(composer.text, 'Use this screenshot as the layout reference')

    async def test_inbox_shows_retry_for_failed_image_delivery(self):
        from agent_orchestrator import lead_chat

        queued = self.store.write("INSERT INTO lead_queue(chat,prompt,kind) VALUES('lead','Original request','plan')")
        with patch('agent_orchestrator.engine.start', side_effect=ValueError('reservation failed')):
            lead_chat.pump(self.store)
        notice = self.store.one('SELECT id FROM inbox WHERE retry_queue=?', (queued,))
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.click('#--content-tab-questions-pane')
            log = app.query_one('#questions', RichLog)
            await wait_for_log_row(pilot, log, f'/retry {queued}')
            self.assertNotIn(f"/answer {notice['id']} ", '\n'.join(line.text for line in log.lines))

    async def test_bare_uri_preserves_literal_apostrophes_among_shell_paths(self):
        from textual.events import Paste
        import shlex

        folder = Path(self.temp.name)
        wanted = folder / "team's draft's.png"
        other = folder / 'teams drafts.png'
        wanted.write_bytes(b'wanted')
        other.write_bytes(b'other')
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            uri = folder.as_uri() + "/team's%20draft's.png"
            app.query_one(Composer).post_message(Paste(shlex.quote(str(other)) + ' ' + uri))
            await pilot.pause()
            self.assertEqual(app.pending_images(), [other, wanted])
            self.assertEqual(app.query_one(Composer).text, '')

    async def test_undecodable_file_uris_never_attach_a_replacement_filename(self):
        from textual.events import Paste

        folder = Path(self.temp.name)
        replacement = folder / '\ufffd.png'
        replacement.touch()
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            for encoded in ('%FE.png', '%FF.png'):
                uri = folder.as_uri() + '/' + encoded
                composer.load_text('')
                composer.post_message(Paste(uri))
                await pilot.pause()
                self.assertEqual(composer.text, uri)
                self.assertEqual(app.pending_images(), [])
            composer.post_message(Paste(replacement.as_uri()))
            await pilot.pause()
            self.assertEqual(app.pending_images(), [replacement])

    async def test_cumulative_attachment_limits_preserve_draft(self):
        from PIL import Image
        from textual.events import Paste
        from agent_orchestrator import attachments

        still = Path(self.temp.name) / 'still.png'
        animation = Path(self.temp.name) / 'animation.gif'
        first = Image.new('RGB', (2, 2), 'blue')
        first.save(still)
        first.save(animation, save_all=True, append_images=[Image.new('RGB', (2, 2), 'red')])
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            composer = app.query_one(Composer)
            composer.load_text('Compare both images')
            composer.post_message(Paste(still.as_uri() + ' ' + animation.as_uri()))
            await pilot.pause()
            for limit, budget, error in [('MAX_BYTES', still.stat().st_size + animation.stat().st_size - 1, 'byte limit'),
                                         ('MAX_FRAMES', 2, 'frame limit'), ('MAX_PIXELS', 11, 'pixel')]:
                with self.subTest(limit=limit), patch.object(attachments, limit, budget):
                    await pilot.press('enter')
                    await app.workers.wait_for_complete()
                    self.assertIn(error, str(app.query_one('#notice').render()))
                    self.assertEqual(composer.text, 'Compare both images')
                    self.assertEqual(app.pending_images(), [still, animation])
                    self.assertEqual(self.store.rows('SELECT id FROM lead_queue'), [])
                    self.assertEqual(list((self.store.root / 'attachments').iterdir()), [])

    async def test_truncated_image_preserves_draft(self):
        from textual.events import Paste

        image = Path(self.temp.name) / 'truncated.png'
        image.write_bytes(b'\x89PNG\r\n\x1a\n')
        app = OverseerApp(self.store, 'lead')
        with patch('agent_orchestrator.engine.start') as start:
            async with app.run_test(size=(140, 45)) as pilot:
                await pilot.pause()
                composer = app.query_one(Composer)
                composer.load_text('Inspect this screenshot')
                composer.post_message(Paste(image.as_uri()))
                await pilot.pause()
                await pilot.press('enter')
                await app.workers.wait_for_complete()
                self.assertIn('Invalid or incomplete image: truncated.png', str(app.query_one('#notice').render()))
                self.assertEqual(composer.text, 'Inspect this screenshot')
                self.assertEqual(app.pending_images(), [image])
                self.assertEqual(self.store.rows('SELECT id FROM lead_queue'), [])
                self.assertEqual(list((self.store.root / 'attachments').iterdir()), [])
                start.assert_not_called()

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

    async def test_role_accents_persist_with_attention_focus_and_selection(self):
        self.store.write("UPDATE chats SET status='failed' WHERE id='qa'")
        app = OverseerApp(self.store, 'qa', demo=True)
        async with app.run_test(size=(140, 50)) as pilot:
            await pilot.pause()
            screenshot = app.export_screenshot()
            for chat, label, color in [('lead', 'Planner', '#B794F6'),
                                       ('frontend', 'Implementer', '#49DBE8'),
                                       ('qa', 'Reviewer', '#FFBF47')]:
                card = app.cards[chat]
                self.assertIn(label, screenshot)
                self.assertEqual(card.border_subtitle, label)
                self.assertEqual(card.styles.border_left[1].hex, color)

            review = app.cards['qa']
            self.assertIn('Needs attention', str(review.render()))
            self.assertIn('Selected', review.border_title)
            self.assertEqual(review.styles.border_top[0], 'heavy')
            worker = app.cards['frontend']
            worker.focus()
            await pilot.hover(worker)
            await pilot.pause()
            self.assertIs(app.focused, worker)
            self.assertEqual(worker.styles.border_top[0], 'heavy')
            self.assertEqual(worker.styles.border_left[1].hex, '#49DBE8')
            self.assertEqual(review.styles.border_top[0], 'heavy')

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

    async def test_worker_review_history_keeps_transcripts_and_running_reviewers(self):
        write = self.store.write
        created = self.store.chat('qa')['created']
        for n, parent in enumerate(['design'] * 4 + ['frontend']):
            write("""INSERT INTO chats(id,project,parent,name,role,skill,skill_path,cwd,created,updated)
                     SELECT ?,project,?,'Review: Design the workspace',role,skill,skill_path,cwd,?,?
                     FROM chats WHERE id='qa'""", (f'review-{n}', parent, created + n + 1, created))
            self.store.message(f'review-{n}', 'agent',
                               '{"verdict":"fail","findings":["Finding %d","Full second finding"]}' % n)
        write("""INSERT INTO reviews(task,chat,verdict,revision,fingerprint,ts)
                 VALUES('t-design','review-3','fail','abc','fingerprint',?)""", (created + 8,))
        write("INSERT INTO projects VALUES('other','/example/other','other')")
        write("""INSERT INTO chats(id,project,parent,name,role,skill,skill_path,cwd,created,updated)
                 SELECT 'foreign-review','other',parent,name,role,skill,skill_path,cwd,created,updated
                 FROM chats WHERE id='review-3'""")
        evidence = self.store.rows('SELECT * FROM reviews')
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 90)) as pilot:
            self.assertEqual(set(app.cards), {'lead', 'frontend', 'design', 'review-3', 'review-4'})
            self.assertEqual(app.cards['review-3'].last_content[:4], ('Reviewer', 'Changes needed', '', 'Finding 3'))
            history = app.history['design']
            self.assertIn('4 earlier reviews', str(history.label))
            app.cards['review-3'].focus()
            await pilot.press('tab', 'enter')
            self.assertEqual(app.focused, app.history['design'])
            self.assertEqual(len(app.cards), 9)
            app.cards['review-1'].focus()
            await pilot.press('enter')
            log = app.query_one('#agent-log', RichLog)
            await wait_for_log_row(pilot, log, 'Finding 1')
            self.assertTrue(any('Full second finding' in line.text for line in log.lines))
            await pilot.press('escape')
            self.assertEqual(app.focused, app.cards['review-1'])
            await pilot.click(app.history['design'])
            self.assertNotIn('review-1', app.cards)
            self.assertEqual(app.selected, 'review-1')
            for id_ in ('qa', 'review-0'):
                write("""INSERT INTO runs(id,chat,prompt,kind,status,started)
                         VALUES(?,?,'','review:t-design','running',?)""", ('r-' + id_, id_, created + 10))
            await app.refresh_state()
            self.assertIn('qa', app.cards)
            self.assertEqual(app.cards['review-0'].last_content[1], 'Working')
            self.assertNotIn('Finding 0', app.cards['review-0'].last_content)
            self.assertNotIn('review-3', app.cards)
            self.assertIn('3 earlier reviews', str(app.history['design'].label))
            self.assertIn('review-4', app.cards)
        self.assertEqual(self.store.rows('SELECT * FROM reviews'), evidence)

    async def test_activity_heading_tracks_selected_review_in_collapsed_history(self):
        write = self.store.write
        start = self.store.chat('qa')['created'] + 1
        write("UPDATE chats SET status='finished',skill='find-bugs' WHERE id='qa'")
        write("""INSERT INTO chats(id,project,parent,name,role,skill,skill_path,cwd,created,updated)
                 SELECT 'new-review',project,parent,'New reviewer',role,skill,skill_path,cwd,?,?
                 FROM chats WHERE id='qa'""", (start + 1, start + 1))
        write("""INSERT INTO runs(id,chat,prompt,kind,status,started)
                 VALUES('new-run','new-review','','review:t-design','running',?)""", (start + 1,))
        app = OverseerApp(self.store, 'qa', demo=True)
        async with app.run_test(size=(140, 60)) as pilot:
            self.assertNotIn('qa', app.cards)
            heading = app.query_one('#agent-name')
            self.assertEqual(heading.render().plain,
                             'Review keyboard access · Skill: find-bugs\nTurn finished\n'
                             'The agent has ended its current turn.')
            await pilot.click('#--content-tab-activity')
            await wait_for_log_row(pilot, app.query_one('#agent-log', RichLog), 'Reviewing the design')
            write("""INSERT INTO runs(id,chat,prompt,kind,status,started)
                     VALUES('old-run','qa','','review:t-design','running',?)""", (start,))
            await app.refresh_state()
            self.assertIn('qa', app.cards)
            self.assertIn('Working', heading.render().plain)
            write("UPDATE runs SET status='finished',ended=? WHERE id='old-run'", (start + 2,))
            write("""INSERT INTO reviews(task,chat,verdict,revision,fingerprint,ts)
                     VALUES('t-design','qa','fail','abc','fingerprint',?)""", (start + 2,))
            evidence = self.store.rows('SELECT * FROM reviews')
            await app.refresh_state()
            self.assertNotIn('qa', app.cards)
            self.assertEqual(app.selected, 'qa')
            self.assertEqual(heading.render().plain,
                             'Review keyboard access · Skill: find-bugs\nChanges needed')
            self.assertEqual(app.cards['new-review'].last_content[1], 'Working')
            self.assertIn('1 earlier review', str(app.history['design'].label))
        self.assertEqual(self.store.rows('SELECT * FROM reviews'), evidence)

    async def test_followup_chat_cannot_replace_recorded_review(self):
        write = self.store.write
        start = self.store.chat('qa')['created'] + 1
        for id_, kind, offset in [('review-run', 'review:t-design', 0), ('reply-run', 'chat', 3)]:
            write("""INSERT INTO runs(id,chat,prompt,kind,status,started,ended)
                     VALUES(?,'qa','',?,'finished',?,?)""", (id_, kind, start + offset, start + offset + 2))
        for offset, message in [(1, '{"verdict":"fail","findings":["Keyboard focus is lost"]}'),
                                (4, '{"verdict":"pass","findings":[]}')]:
            write("INSERT INTO messages(chat,role,text,ts) VALUES('qa','agent',?,?)", (message, start + offset))
        write("""INSERT INTO reviews(task,chat,verdict,revision,fingerprint,ts)
                 VALUES('t-design','qa','fail','abc','fingerprint',?)""", (start + 2,))
        app = OverseerApp(self.store, 'qa', demo=True)
        async with app.run_test(size=(140, 60)) as pilot:
            card = app.cards['qa']
            self.assertEqual(card.last_content[1:4], ('Changes needed', '', 'Keyboard focus is lost'))
            await pilot.click(card)
            await wait_for_log_row(pilot, app.query_one('#agent-log', RichLog), 'Review passed')

    async def test_review_activity_keeps_older_verdict_until_display_cutoff(self):
        self.store.message('qa', 'agent', '{"verdict":"fail","findings":["First finding","Second finding"]}')
        verdict = self.store.transcript('qa')[-1]
        self.store.write("""INSERT INTO reviews(task,chat,verdict,revision,fingerprint,ts)
                            VALUES('t-design','qa','fail','abc','fingerprint',?)""", (verdict['ts'],))
        for index in range(150):
            self.store.message('qa', 'tool', f'Tool update {index}')
        app = OverseerApp(self.store, 'qa', demo=True)
        async with app.run_test(size=(140, 60)) as pilot:
            self.assertEqual(app.cards['qa'].last_content[3], 'First finding')
            await pilot.click(app.cards['qa'])
            log = app.query_one('#agent-log', RichLog)
            await wait_for_log_row(pilot, log, 'Second finding')
            self.assertEqual(app.messages['qa'], self.store.transcript('qa', limit=151))
            self.store.write("UPDATE chats SET display_after=? WHERE id='qa'", (verdict['id'],))
            await app.refresh_state()
            self.assertTrue(all('Second finding' not in line.text for line in log.lines))
            self.assertEqual(len(app.messages['qa']), 150)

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
