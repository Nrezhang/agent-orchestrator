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
                self.assertEqual(str(heading.render()), f'{name} · Skill: {skill}')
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
            await app.open_agent(AgentCard.Open('other-lead'))
            self.assertEqual(app.pending_images(), [])
            composer.post_message(Paste(str(first).replace(' ', r'\ ')))
            await pilot.pause()
            self.assertEqual(app.pending_images(), [first])
            await app.open_agent(AgentCard.Open('lead'))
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
