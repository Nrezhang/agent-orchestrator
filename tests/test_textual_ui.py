"""Real widget interactions against disposable ledgers; no live providers."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from textual.widgets import TabbedContent, RichLog, Select
from agent_orchestrator import demo
from agent_orchestrator.store import Store, dumps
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
            self.assertTrue(app.activity_details)
            await pilot.click('#back')
            self.assertEqual(app.query_one('#team-tabs', TabbedContent).active, 'agents')
            self.assertEqual(app.focused, app.cards['frontend'])
            app.save_screenshot(str(Path(self.temp.name) / 'workspace.svg'))

    async def test_stored_conversations_and_activity_detail(self):
        from agent_orchestrator.engine import event_text

        reply = "Paragraph one.\n\n```python\n    print(42)\n```\n" + "More text\n" * 12 + "Last reply line."
        encoded = json.dumps({"answer": reply})
        for chat in ("lead", "frontend"):
            self.store.message(chat, "agent", event_text({"type": "agent_message", "text": encoded}))
        literal = '{"answer": "literal user JSON"}'
        self.store.message("lead", "you", literal)
        self.store.message("lead", "agent", json.dumps({
            "summary": "One decision", "question": "Which color?", "tasks": [],
            "options": [{"label": "Sky blue", "value": "blue"}, {"label": "Mint", "value": "green"}]}))
        self.store.message("lead", "agent", json.dumps({"question": "Use the saved palette?", "review_skill": "palette-qa", "features": [
            {"id": "f-color", "title": "Color picker", "criteria": "Shows the chosen color", "depends_on": "Palette",
             "tasks": [{"title": "Build picker", "prompt": "Export chosen colors",
                        "skill": "textual-tui", "definition_of_done": "Verify the CSV round trip"}]}]}))
        example = '{"question":"Color?", "response":"Blue", "examples":["sky"]}'
        self.store.message("frontend", "agent", example)
        document = json.dumps({"summary": "Example", "tasks": [], "payload": "this is the file to save"}, indent=2)
        self.store.message("frontend", "agent", document)
        geojson = json.dumps({"type": "FeatureCollection", "features": [
            {"type": "Feature", "id": "park", "properties": {},
             "geometry": {"type": "Point", "coordinates": [12, 34]}}]}, indent=2)
        self.store.message("frontend", "agent", geojson)
        review = '{"verdict":"fail","findings":["Missing default color"]}'
        self.store.message("lead", "desk", "Color review (c-review) finished.\n" + review)
        blank_error = "{'message': '', 'code': 'quota_exceeded'}"
        self.store.message("frontend", "error", blank_error)
        self.store.message("frontend", "agent", review)
        self.store.message("frontend", "tool", event_text({
            "type": "command_execution", "command": "cat settings", "aggregated_output": "No such file"}))
        self.store.message("frontend", "tool", event_text({
            "type": "file_change", "changes": [{"kind": "update", "path": "settings.py"}]}))
        assignment = "Using frontend-design | main"
        self.store.message("frontend", "desk", assignment)
        command = dumps(["python", "check.py"])
        self.store.message("frontend", "check", f"exit 0: {command}\nAll checks finished")
        self.store.message("frontend", "check", f"exit 1: {command}\nExpected blue, got green")
        self.store.message("frontend", "error", "{'message': 'Connection lost'}")
        app = OverseerApp(self.store, "lead", demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            await pilot.click(app.cards["frontend"])
            log = app.query_one("#agent-log", RichLog)
            await wait_for_log_row(pilot, log, "Connection lost")
            for details in (False, True):
                if details:
                    await pilot.press("ctrl+r")
                lead, worker = ("\n".join(line.text.rstrip() for line in app.query_one(id_, RichLog).lines)
                                for id_ in ("#chat", "#agent-log"))
                for pane in (lead, worker):
                    self.assertIn(reply, pane)
                    self.assertNotIn(encoded, pane)
                self.assertIn("Color review finished.\nChanges needed\n• Missing default color", lead)
                self.assertNotIn(review, lead)
                self.assertIn(document, worker)
                self.assertIn(geojson, worker)
                for snippet in (literal, "Which color?", "• Sky blue", "• Mint", "Color picker",
                                "Use the saved palette?", "Shows the chosen color", "Depends on: Palette", "• Build picker",
                                "Feature ID: f-color", "Skill: textual-tui", "Review skill: palette-qa",
                                "Scope: Export chosen colors", "Definition of done: Verify the CSV round trip"):
                    self.assertIn(snippet, lead)
                for snippet in (example, "Needs attention\n" + blank_error, "Changes needed\n• Missing default color",
                                "$ cat settings\nNo such file",
                                "Update: settings.py", "Passed: python check.py", "Failed (exit 1): python check.py",
                                "Expected blue, got green", "Needs attention\nConnection lost"):
                    self.assertIn(snippet, worker)
                self.assertEqual("All checks finished" in worker, details)
                self.assertEqual(assignment in worker, details)
            self.assertIn(encoded, [m["text"] for m in self.store.transcript("lead")])

    async def test_split_question_and_status_after_freeform_error(self):
        split = ("Use separate feature PRs?\n- Logging: record changes\n- Totals: show counts"
                 "\n\nOriginal request: Log 2 tasks added. Then show totals (c-demo)"
                 "\nSelect decision #1 to choose.")
        self.store.message('lead', 'desk', split)
        self.store.message('lead', 'error', '{[1, 2]}')
        self.store.message('lead', 'agent', dumps({'operation': {
            'action': 'status', 'feature': 'f-demo', 'task': 't-demo', 'instructions': 'Include check results'}}))
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(160, 45)) as pilot:
            log = app.query_one('#chat', RichLog)
            await wait_for_log_row(pilot, log, 'Action: status')
            for details in (False, True):
                if details:
                    await pilot.press('ctrl+r')
                body = '\n'.join(line.text.rstrip() for line in log.lines)
                self.assertIn(split, body)
                self.assertIn('Needs attention\n{[1, 2]}', body)
                self.assertIn('Lead replies\nAction: status\nFeature: f-demo\nTask: t-demo\nInstructions: Include check results', body)

    async def test_skills_command_expands_paths_and_keeps_replies_readable(self):
        path = '/fixture (c-test)/example/SKILL.md'
        reply = '{"answer":"The reply stays readable."}'
        self.store.message('lead', 'agent', reply)
        app = OverseerApp(self.store, 'lead', demo=True)
        with patch('agent_orchestrator.skills.catalog', return_value={'example': Path(path)}):
            async with app.run_test(size=(140, 45)) as pilot:
                await pilot.pause()
                app.query_one(Composer).load_text('/skills')
                await pilot.press('enter')
                log = app.query_one('#chat', RichLog)
                await wait_for_log_row(pilot, log, 'Available skills: example')
                self.assertFalse(any(path in line.text for line in log.lines))
                await pilot.press('ctrl+r')
                await wait_for_log_row(pilot, log, 'example: ' + path)
                body = '\n'.join(line.text for line in log.lines)
                self.assertIn('The reply stays readable.', body)
                self.assertNotIn(reply, body)

    async def test_queued_prompt_keeps_its_literal_body(self):
        from agent_orchestrator.lead_chat import submit

        prompt = '{\n  "example": "2 tasks added. Keep this text (c-note)"\n}'
        self.store.write("UPDATE runs SET chat='lead' WHERE id='r-demo-active'")
        with patch('agent_orchestrator.engine.start') as start:
            submit(self.store, 'lead', prompt)
            start.assert_not_called()
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            log = app.query_one('#chat', RichLog)
            await wait_for_log_row(pilot, log, 'Message queued for Lead:')
            for details in (False, True):
                if details:
                    await pilot.press('ctrl+r')
                self.assertIn('Message queued for Lead:\n' + prompt, '\n'.join(line.text.rstrip() for line in log.lines))

    def test_deep_json_records_fall_back_to_the_original_text(self):
        from agent_orchestrator.tui import activity_text, agent_text, desk_text

        nested = '[' * 1100 + '0' + ']' * 1100
        self.assertEqual(desk_text(nested), nested)
        self.assertEqual(agent_text(nested), nested)
        question = json.dumps({'question': 'Choose?', 'options': nested})
        self.assertEqual(agent_text(question), question)
        for role, prefix in (('tool', 'Changes: '), ('check', 'exit 1: ')):
            for details in (False, True):
                self.assertEqual(activity_text(role, prefix + nested, details), prefix + nested)

    async def test_review_card_and_conversation_follow_recorded_findings(self):
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            await app.open_agent(AgentCard.Open('qa'))
            for verdict, findings, summary, heading in (
                ('pass', ['Focus is missing'], 'Keyboard review', 'Changes needed'),
                ('fail', [], 'Check failed', 'Changes needed'),
                ('pass', [], 'Checks complete', 'Review passed'),
            ):
                self.store.message('qa', 'agent', json.dumps(dict(verdict=verdict, findings=findings, summary=summary)))
                await app.refresh_state()
                log = app.query_one('#agent-log', RichLog)
                await wait_for_log_row(pilot, log, summary)
                expected = '\n'.join([heading, summary] + ['• ' + item for item in findings])
                self.assertIn(expected, '\n'.join(line.text.rstrip() for line in log.lines))
                self.assertEqual(app.cards['qa'].has_class('attention'), heading == 'Changes needed')
                self.assertEqual(app.cards['qa'].last_content[1], 'Changes needed' if findings or verdict == 'fail' else 'Ready')

    async def test_skill_plans_show_recorded_actions_in_both_modes(self):
        self.store.message('lead', 'agent', json.dumps({'summary': 'Finding specialists', 'searches': ['keyboard navigation']}))
        self.store.message('lead', 'agent', json.dumps({'summary': 'Installing specialists', 'installs': [
            {'skill': 'keyboard-qa', 'source': 'https://example.org/skills', 'reason': 'Tests focus order'}]}))
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            log = app.query_one('#chat', RichLog)
            await wait_for_log_row(pilot, log, 'Installing specialists')
            for details in (False, True):
                if details:
                    await pilot.press('ctrl+r')
                body = '\n'.join(line.text.rstrip() for line in log.lines)
                self.assertIn('Finding specialists\n\nSearch: keyboard navigation', body)
                self.assertIn('Installing specialists\n\nInstall: keyboard-qa\nSource: https://example.org/skills\nReason: Tests focus order', body)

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
                app.query_one('#decision-option', Select).value = 'Keep archived projects hidden'
                await pilot.pause()
                self.assertEqual(composer.text, 'Keep archived projects hidden')
                await pilot.press('enter')
                await app.workers.wait_for_complete()
                send.assert_called_once_with(app.root, 'lead', f'/answer {number} Keep archived projects hidden')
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
