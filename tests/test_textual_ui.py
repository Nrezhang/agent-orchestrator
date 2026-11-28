"""Real widget interactions against disposable ledgers; no live providers."""
import asyncio
import json
import sqlite3
import subprocess
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from textual.widgets import TabbedContent, RichLog, Select, OptionList, Input, Static
from textual.containers import VerticalScroll
from agent_orchestrator import commands, demo, engine, features, lead_actions
from agent_orchestrator.store import Store, dumps
from agent_orchestrator.textual_ui import OverseerApp, Composer, AgentCard, read_state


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

    async def test_delivery_waits_for_a_fresh_snapshot_when_polling_is_active(self):
        import threading
        sent = threading.Event()
        app = OverseerApp(self.store, 'lead')
        def deliver(*args):
            sent.set()
            return 'Sent'
        with patch('agent_orchestrator.textual_ui.background', side_effect=deliver):
            async with app.run_test(size=(140, 60)) as pilot:
                async with app.refresh_lock:
                    pending = asyncio.create_task(app.deliver_activity('frontend', 'Direction'))
                    self.assertTrue(await asyncio.to_thread(sent.wait, 3))
                    await pilot.pause()
                    self.assertFalse(pending.done())
                await pending

    async def test_activity_send_targets_agent_and_preserves_navigation_drafts(self):
        app = OverseerApp(self.store, 'lead')
        with patch('agent_orchestrator.textual_ui.background') as send:
            async with app.run_test(size=(140, 60)) as pilot:
                await app.open_agent(AgentCard.Open('frontend'))
                editor = app.query_one('#activity-composer')
                editor.load_text('First worker instructions')
                await app.open_agent(AgentCard.Open('design'))
                editor.load_text('Design draft')
                await app.open_agent(AgentCard.Open('frontend'))
                self.assertEqual(editor.text, 'First worker instructions')
                editor.action_send()
                await app.workers.wait_for_complete()
                send.assert_called_once_with(app.root, 'frontend', 'First worker instructions', [])
                self.assertEqual(editor.text, '')
                await app.open_agent(AgentCard.Open('design'))
                self.assertEqual(editor.text, 'Design draft')
                send.side_effect = ValueError('Busy')
                editor.action_send()
                await app.workers.wait_for_complete()
                self.assertEqual(editor.text, 'Design draft')
                self.assertIn('Busy', app.query_one('#activity-notice').render().plain)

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
            await app.refresh_state(navigation=True)
            await check('qa', 'Changes needed', 'red')
            self.store.write("UPDATE tasks SET status='verified' WHERE id='t-design'")
            await app.refresh_state(navigation=True)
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
                await app.refresh_state(navigation=True)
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
            await app.refresh_state(navigation=True)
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
            await app.refresh_state(navigation=True)
            self.assertIn('Est. $0.1200 (1/2 runs priced)', str(bar.render()))
            self.assertIn('Cached 4,000', str(bar.render()))
            self.limits.return_value = {'status': 'ready', 'windows': [
                {'name': 'codex', 'remaining_percent': 75, 'window_minutes': 300}]}
            await app.refresh_state(navigation=True)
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
                await app.refresh_state(navigation=True)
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
                await app.refresh_state(navigation=True)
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
        for code in (0, 1):
            self.store.message("frontend", "tool", event_text({
                "type": "command_execution", "command": "test -f missing",
                "aggregated_output": "", "exit_code": code,
                "status": "completed" if code == 0 else "failed"}))
        self.store.message("frontend", "tool", event_text({
            "type": "command_execution", "command": "interrupted command", "status": "failed"}))
        self.store.message("frontend", "tool", event_text({
            "type": "file_change", "changes": [{"kind": "update", "path": "settings.py"}]}))
        self.store.message("frontend", "tool", event_text({
            "type": "file_change", "changes": [{"kind": "update", "path": "locked.py"}],
            "status": "failed", "error": "Permission denied"}))
        self.store.message("frontend", "tool", event_text({
            "type": "mcp_tool_call", "server": "fixture", "tool": "lookup", "status": "completed"}))
        self.store.message("frontend", "tool", event_text({
            "type": "mcp_tool_call", "server": "fixture", "tool": "save", "status": "failed",
            "error": {"message": "Access denied"}}))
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
                for snippet in (example, "Failure\n" + blank_error, "Changes needed\n• Missing default color",
                                "$ cat settings\nNo such file",
                                "$ test -f missing\n\nPassed (exit 0)\nStatus: completed",
                                "$ test -f missing\n\nFailed (exit 1)\nStatus: failed",
                                "$ interrupted command\n\nStatus: failed",
                                "Update: settings.py", "Update: locked.py\nStatus: failed\nError: Permission denied",
                                "MCP tool: fixture/lookup\nStatus: completed",
                                "MCP tool: fixture/save\nStatus: failed\nError: " + dumps({"message": "Access denied"}),
                                "Passed: python check.py", "Failed (exit 1): python check.py",
                                "Expected blue, got green", "Failure\nConnection lost"):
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

    def test_mcp_tool_identity_and_outcomes_survive_ingestion_and_formatting(self):
        from agent_orchestrator.engine import event_text
        from agent_orchestrator.tui import activity_text

        for status, error in (('completed', None), ('failed', 'Access denied'),
                              ('failed', {'message': 'Server unavailable', 'code': 'offline'})):
            with self.subTest(status=status, error=error):
                stored = event_text(dict(type='mcp_tool_call', server='fixture', tool='lookup',
                                         status=status, error=error))
                expected = 'MCP tool: fixture/lookup\nStatus: ' + status
                if error:
                    expected += '\nError: ' + (error if isinstance(error, str) else dumps(error))
                for details in (False, True):
                    self.assertEqual(activity_text('tool', stored, details), expected)

    def test_file_change_outcomes_survive_ingestion_and_formatting(self):
        from agent_orchestrator.engine import event_text
        from agent_orchestrator.tui import activity_text

        for status, error in (('completed', None), ('failed', 'Permission denied'),
                              ('failed', {'message': 'Patch rejected', 'code': 'invalid_patch'})):
            with self.subTest(status=status, error=error):
                event = dict(type='file_change', changes=[dict(kind='update', path='settings.py')],
                             status=status, error=error)
                stored = event_text(event)
                for details in (False, True):
                    rendered = activity_text('tool', stored, details)
                    self.assertIn('Update: settings.py\nStatus: ' + status, rendered)
                    if error:
                        self.assertIn('Error: ' + (error if isinstance(error, str) else dumps(error)), rendered)
        failed = event_text(dict(type='file_change', changes=[], status='failed', error='No patch applied'))
        for details in (False, True):
            self.assertIn('Status: failed\nError: No patch applied', activity_text('tool', failed, details))
        legacy = 'Changes: ' + dumps([dict(kind='update', path='settings.py')])
        self.assertEqual(activity_text('tool', legacy, False), 'Update: settings.py')
        self.assertEqual(activity_text('tool', legacy, True), 'Update: settings.py\n' + legacy)

    def test_deep_json_records_fall_back_to_the_original_text(self):
        from agent_orchestrator.tui import activity_text, agent_text, desk_text

        nested = '[' * 1100 + '0' + ']' * 1100
        self.assertEqual(desk_text(nested), nested)
        self.assertEqual(agent_text(nested), nested)
        question = json.dumps({'question': 'Choose?', 'options': []})
        with patch('agent_orchestrator.tui.choices', side_effect=RecursionError):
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
                await app.refresh_state(navigation=True)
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

    async def test_keyboard_decision_and_grouped_project_check(self):
        self.store.write("UPDATE runs SET status='finished' WHERE chat='frontend'")
        number = self.store.one("SELECT inbox_id FROM lead_questions WHERE id='q-demo'")['inbox_id']
        for task in self.store.tasks() + self.store.tasks()[:1]:
            self.store.question('lead', f"Checks need configuration or attention for {task['title']}: "
                                "Configure this project's check in Lead with /feature-check COMMAND [ARGS]",
                                task_id=task['id'])
        app = OverseerApp(self.store, 'lead')

        def delivered(store, *args, queued_id, **kwargs):
            queued = store.one('SELECT * FROM lead_queue WHERE id=?', (queued_id,))
            with store.db:
                commands.lead_chat.close_decision(store, queued)
                store.db.execute('DELETE FROM lead_queue WHERE id=?', (queued_id,))
                store.db.execute("UPDATE lead_questions SET status='answered' WHERE inbox_id=?", (number,))
            return 'fake-run'

        with patch('agent_orchestrator.engine.start', side_effect=delivered) as start:
            async with app.run_test(size=(72, 48)) as pilot:
                app.query_one(Composer).load_text('Unrelated draft')
                await pilot.click('#--content-tab-questions-pane')
                listing = app.query_one('#questions', OptionList)
                listing.focus()
                await pilot.press('home', 'enter')
                app.screen.query_one('#inbox-answer').focus()
                await pilot.press('enter')
                self.assertEqual(app.decision_id, number)
                await pilot.press('y', 'enter')
                await app.workers.wait_for_complete()
                start.assert_called_once()
                self.assertEqual(start.call_args.args[1], 'frontend')
                decision = self.store.one('SELECT closed,answer FROM inbox WHERE id=?', (number,))
                self.assertIsNotNone(decision['closed'])
                self.assertEqual(decision['answer'], 'y')
                await pilot.pause()
                self.assertEqual(app.query_one(Composer).text, 'Unrelated draft')
                self.assertEqual(listing.option_count, 2)
                listing.focus()
                await pilot.press('home', 'enter')
                detail = str(app.screen.query_one('#inbox-detail Static').render())
                for task in self.store.tasks():
                    self.assertEqual(detail.count(task['id']), 1)
                app.screen.query_one(Input).value = 'python3 -V'
                await pilot.click('#inbox-configure')
                await pilot.pause()
                self.assertIn('Project check configured', str(listing.get_option_at_index(1).prompt))
                self.assertEqual(app.query_one(Composer).text, 'Unrelated draft')
                self.assertEqual(self.store.rows('SELECT * FROM checks'), [])

    def test_invalid_project_check_groups_new_and_legacy_notices(self):
        (self.store.root / 'checks.json').write_text('{"p-demo":[]}')
        self.store.write("""INSERT INTO features(id,project,title,prompt,base,target_branch,branch,
                         review_skill,created,updated) VALUES('f','p-demo','Feature','','base','main','f','qa',0,0)""")
        self.store.write("UPDATE tasks SET feature='f',status='needs_review'")
        for task in self.store.tasks():
            lead_actions.after_worker(self.store, task['id'])
        notices = self.store.rows("SELECT * FROM inbox WHERE category='check_configuration'")
        self.assertEqual({q['task_id'] for q in notices}, {'t-design', 't-nav'})
        self.store.write("UPDATE inbox SET question='Project check cannot run' WHERE id=?", (notices[0]['id'],))
        self.store.write("UPDATE inbox SET category='notice' WHERE id=?", (notices[1]['id'],))
        items = read_state(self.store.root, 'lead', {})['inbox']
        grouped = [item for item in items if 'configure' in item['actions']]
        self.assertEqual(len(grouped), 1)
        self.assertCountEqual(grouped[0]['members'], [q['id'] for q in notices])
        for task in self.store.tasks():
            self.assertIn(task['id'], grouped[0]['detail'])

    async def test_inbox_configuration_keeps_command_saved_by_another_reviewer(self):
        import fcntl

        number = self.store.question('lead', 'Checks need configuration or attention for Design: '
                                     "Configure this project's check in Lead with /feature-check COMMAND [ARGS]",
                                     task_id='t-design')
        app = OverseerApp(self.store, 'lead')
        flock = fcntl.flock
        competing = True

        def lock_after_other_reviewer(file, operation):
            nonlocal competing
            if competing:
                competing = False
                other = Store(app.root)
                try:
                    commands.execute(other, 'lead', '/feature-check first-command')
                finally:
                    other.close()
            return flock(file, operation)

        async with app.run_test(size=(100, 42)) as pilot:
            await pilot.click('#--content-tab-questions-pane')
            listing = app.query_one('#questions', OptionList)
            listing.highlighted = listing.get_option_index(str(number))
            listing.focus()
            await pilot.press('enter')
            app.screen.query_one(Input).value = 'second-command'
            with patch.object(fcntl, 'flock', side_effect=lock_after_other_reviewer):
                await pilot.click('#inbox-configure')
                await app.workers.wait_for_complete()
            self.assertIn('already configured', str(app.screen.query_one('#action-status').render()))
            self.assertEqual(features.check_command(self.store, 'p-demo'), ['first-command'])
            commands.execute(self.store, 'lead', '/feature-check replacement')
            self.assertEqual(features.check_command(self.store, 'p-demo'), ['replacement'])

    async def test_dismissed_member_prevents_group_configuration_after_dialog_reread(self):
        import fcntl

        self.store.write("""INSERT INTO features(id,project,title,prompt,base,target_branch,branch,
                         review_skill,created,updated) VALUES('f','p-demo','Feature','','base','main','f','qa',0,0)""")
        members = [self.store.question('lead', 'Missing check', category='check_configuration', task_id=t['id'])
                   for t in self.store.tasks()]
        app = OverseerApp(self.store, 'lead')
        flock = fcntl.flock

        def dismiss_before_lock(file, operation):
            other = Store(app.root)
            try:
                commands.execute(other, 'lead', f'/dismiss {members[-1]}')
            finally:
                other.close()
            return flock(file, operation)

        async with app.run_test(size=(100, 42)) as pilot:
            await pilot.click('#--content-tab-questions-pane')
            listing = app.query_one('#questions', OptionList)
            listing.highlighted = listing.get_option_index(str(members[0]))
            listing.focus()
            await pilot.press('enter')
            app.screen.query_one(Input).value = 'my-check'
            with patch.object(fcntl, 'flock', side_effect=dismiss_before_lock):
                await pilot.click('#inbox-configure')
                await app.workers.wait_for_complete()
            self.assertIn('item changed', str(app.screen.query_one('#action-status').render()))
            self.assertEqual(app.screen.query_one(Input).value, 'my-check')
            self.assertFalse((app.root / 'checks.json').exists())
            self.assertEqual(self.store.one("SELECT check_command FROM features WHERE id='f'")['check_command'], '[]')

    async def test_group_dismissal_requires_current_members_and_configured_check(self):
        import fcntl

        path = self.store.root / 'checks.json'
        members = [self.store.question('lead', 'Missing check', category='check_configuration', task_id=t['id'])
                   for t in self.store.tasks()]
        app = OverseerApp(self.store, 'lead')
        flock = fcntl.flock
        path.write_text('{"p-demo":["check"]}')
        async with app.run_test(size=(100, 42)) as pilot:
            await pilot.click('#--content-tab-questions-pane')
            for change in ('close later member', 'remove check', 'no change'):
                with self.subTest(change=change):
                    self.store.write('UPDATE inbox SET closed=NULL WHERE id=?', (members[-1],))
                    path.write_text('{"p-demo":["check"]}')
                    await app.refresh_state(navigation=True)
                    listing = app.query_one('#questions', OptionList)
                    listing.highlighted = listing.get_option_index(str(members[0]))
                    listing.focus()
                    await pilot.press('enter')

                    def change_before_lock(file, operation):
                        if change == 'close later member':
                            other = Store(app.root)
                            try:
                                commands.execute(other, 'lead', f'/dismiss {members[-1]}')
                            finally:
                                other.close()
                        elif change == 'remove check':
                            path.write_text('{}')
                        return flock(file, operation)

                    with patch.object(fcntl, 'flock', side_effect=change_before_lock):
                        await pilot.click('#inbox-dismiss')
                        await app.workers.wait_for_complete()
                    closed = [self.store.one('SELECT closed FROM inbox WHERE id=?', (n,))['closed'] for n in members]
                    if change == 'no change':
                        self.assertTrue(all(closed))
                    else:
                        self.assertIsNone(closed[0])
                        self.assertEqual(closed[-1] is None, change == 'remove check')
                        self.assertIn('item changed', str(app.screen.query_one('#action-status').render()))
                        await pilot.press('escape')

    async def test_unreadable_settings_offer_file_repair_and_preserve_other_projects(self):
        number = self.store.question('lead', 'Missing check', category='check_configuration', task_id='t-design')
        path = self.store.root / 'checks.json'
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(100, 42)) as pilot:
            await pilot.click('#--content-tab-questions-pane')
            for invalid, error in (('{"other":["keep"],', 'Expecting'), ('[]', 'expected a JSON object')):
                with self.subTest(invalid=invalid):
                    path.write_text(invalid)
                    await app.refresh_state(navigation=True)
                    listing = app.query_one('#questions', OptionList)
                    listing.highlighted = listing.get_option_index(str(number))
                    listing.focus()
                    await pilot.press('enter')
                    body = str(app.screen.query_one('#inbox-detail Static').render())
                    for expected in ('Repair checks.json', error, 'Repair or restore', 't-design'):
                        self.assertIn(expected, body)
                    self.assertFalse(app.screen.query('#inbox-configure'))
                    self.assertFalse(app.screen.query('#inbox-dismiss'))
                    with self.assertRaises(features.CheckSettingsFileError):
                        commands.execute(self.store, 'lead', '/feature-check replacement')
                    self.assertEqual(path.read_text(), invalid)
                    await pilot.press('escape')
            path.write_text('{"other":["keep"]}')
            commands.execute(self.store, 'lead', '/feature-check new-check', configuration_ids=[number])
            self.assertEqual(features.read_project_check(app.root, 'other'), ['keep'])

    async def test_long_title_and_git_errors_keep_inbox_actions_and_drafts_accessible(self):
        self.store.write("UPDATE tasks SET title=? WHERE id='t-design'", ('Long task ' * 20,))
        number = self.store.one("SELECT id FROM inbox WHERE question LIKE 'Review required:%'")['id']
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(100, 42)) as pilot:
            composer = app.query_one(Composer)
            composer.load_text('Unsent Lead draft')
            await pilot.click('#--content-tab-questions-pane')
            listing = app.query_one('#questions', OptionList)
            listing.highlighted = listing.get_option_index(str(number))
            listing.focus()
            await pilot.press('enter')
            await pilot.resize_terminal(40, 16)
            await pilot.pause()
            for selector in ('#inbox-check', '#inbox-review', '#inbox-back'):
                button = app.screen.query_one(selector)
                x, y = button.region.center
                self.assertIs(app.screen.get_widget_at(int(x), int(y))[0], button)
            app.screen.query_one(Input).value = 'my-check'
            app.screen.query_one('#inbox-check').active_effect_duration = 0
            for error in (subprocess.TimeoutExpired('git diff', 30),
                          subprocess.CalledProcessError(1, ['git', 'diff'])):
                with self.subTest(error=type(error).__name__), patch.object(engine, 'fingerprint', side_effect=error):
                    await pilot.click('#inbox-check')
                    await app.workers.wait_for_complete()
                    self.assertIn(str(error), str(app.screen.query_one('#action-status').render()))
                    self.assertEqual(app.screen.query_one(Input).value, 'my-check')
            await pilot.click('#inbox-back')
            self.assertFalse(app.screen.query('#inbox-back'))
            self.assertEqual(composer.text, 'Unsent Lead draft')
            self.assertEqual(self.store.rows('SELECT * FROM checks'), [])

    def test_two_reviewers_can_deliver_only_one_mediated_answer(self):
        number = self.store.one("SELECT inbox_id FROM lead_questions WHERE id='q-demo'")['inbox_id']
        self.store.write("UPDATE inbox SET category='decision' WHERE id=?", (number,))
        self.store.write("UPDATE runs SET status='finished' WHERE chat='frontend'")
        second = Store(self.store.root)
        self.addCleanup(second.close)
        resume = engine.resume_question_agent

        def answer_while_first_is_delivering(*args, **kwargs):
            run = resume(*args, **kwargs)
            state = read_state(second.root, 'lead', {})
            item = next(i for i in state['inbox'] if i['id'] == number)
            self.assertNotIn('answer', item['actions'])
            self.assertNotIn('dismiss', item['actions'])
            self.assertEqual(item['task'], 't-nav')
            with self.assertRaisesRegex(ValueError, 'original decision'):
                commands.execute(second, 'lead', f'/answer {number} Second reply')
            return run

        with patch.object(engine, 'resume_question_agent', side_effect=answer_while_first_is_delivering), \
                patch.object(engine.skills, 'resolve', return_value=self.temp.name), \
                patch('agent_orchestrator.engine.subprocess.Popen') as launch, \
                patch.object(commands.lead_chat, 'submit') as lead_submit:
            launch.return_value.pid = 12345
            commands.execute(self.store, 'lead', f'/answer {number} First reply')
            launch.assert_called_once()
            lead_submit.assert_not_called()
        self.assertIsNone(self.store.one('SELECT answer FROM inbox WHERE id=?', (number,))['answer'])
        pending = json.loads(self.store.one("SELECT pending_submission FROM runs WHERE chat='frontend' AND status='running'")['pending_submission'])
        self.assertEqual(pending['decision_answer'], 'First reply')

    async def test_inbox_review_uses_assignment_and_failure_opens_reporting_chat(self):
        number = self.store.question('qa', 'Run failed: reviewer could not read the worktree')
        self.store.write("UPDATE chats SET status='failed' WHERE id='qa'")
        self.store.write("INSERT INTO automatic_reviews(task,skill) VALUES('t-design','find-bugs')")
        app = OverseerApp(self.store, 'lead')
        with patch.object(engine, 'review', return_value='fake-review') as review:
            async with app.run_test(size=(100, 40)) as pilot:
                await pilot.click('#--content-tab-questions-pane')
                listing = app.query_one('#questions', OptionList)
                listing.highlighted = listing.get_option_index(str(number))
                listing.focus()
                await pilot.press('enter')
                await pilot.click('#inbox-activity')
                await pilot.pause()
                self.assertEqual(app.query_one('#team-tabs').active, 'activity')
                self.assertEqual(app.selected, 'qa')
                await pilot.click('#--content-tab-questions-pane')
                notice = self.store.one("SELECT id FROM inbox WHERE question LIKE 'Review required:%'")
                listing.highlighted = listing.get_option_index(str(notice['id']))
                listing.focus()
                await pilot.press('enter')
                await pilot.click('#inbox-review')
                await pilot.pause()
                review.assert_called_once()
                self.assertEqual(review.call_args.args[1:], ('t-design', 'find-bugs'))

    async def test_review_details_repair_activity_and_stale_actions(self):
        findings = [dict(severity='medium', detail='Read every wrapped word. ' * 5) for _ in range(30)]
        findings.append(dict(severity='high', detail='Final keyboard finding'))
        number = self.store.question('qa', 'QA found issues: many', findings=findings)
        app = OverseerApp(self.store, 'lead')
        with patch('agent_orchestrator.textual_ui.background') as command:
            async with app.run_test(size=(62, 46)) as pilot:
                await pilot.click('#--content-tab-questions-pane')
                listing = app.query_one('#questions', OptionList)

                async def open_review():
                    listing.highlighted = listing.get_option_index(str(number))
                    listing.focus()
                    await pilot.press('enter')

                await open_review()
                detail = app.screen.query_one('#inbox-detail', VerticalScroll)
                detail.focus()
                await pilot.press('end')
                await pilot.pause(.3)
                self.assertTrue(detail.is_vertical_scroll_end)
                self.assertEqual(detail.max_scroll_x, 0)
                content = str(detail.query_one(Static).render())
                self.assertTrue(content.endswith('Finding 31\nseverity: high\ndetail: Final keyboard finding'))
                self.store.write("UPDATE chats SET status='running' WHERE id='design'")
                await pilot.click('#inbox-review')
                await pilot.pause()
                self.assertIn('item changed', str(app.screen.query_one('#action-status').render()))
                command.assert_not_called()
                await pilot.press('escape')
                await app.refresh_state(navigation=True)
                prompt = str(listing.get_option_at_index(listing.get_option_index(str(number))).prompt)
                self.assertIn('Repair in progress', prompt)
                self.assertIn('Design the workspace (design)', prompt)
                await open_review()
                content = str(app.screen.query_one('#inbox-detail', VerticalScroll).query_one(Static).render())
                self.assertIn('Repair in progress by Design the workspace (design).', content)
                self.assertIn('Final keyboard finding', content)
                self.assertFalse(app.screen.query('#inbox-review'))
                self.assertFalse(app.screen.query('#inbox-check'))
                self.store.message('design', 'tool', '$ inspect fixture')
                self.store.message('design', 'agent', dumps({'answer': 'Repair started.\n' * 30 + 'Last repair line.'}))
                await app.refresh_state(navigation=True)
                await pilot.click('#inbox-activity')
                await pilot.pause()
                self.assertEqual(app.selected, 'design')
                self.assertEqual(app.query_one('#team-tabs').active, 'activity')
                log = app.query_one('#agent-log', RichLog)
                last = await wait_for_log_row(pilot, log, 'Last repair line.')
                action = await wait_for_log_row(pilot, log, '$ inspect fixture')
                self.assertLess(action, last)
                log.focus()
                await pilot.press('home', 'end')
                await pilot.pause(.3)
                self.assertGreater(log.scroll_y, 0)
                self.assertTrue(log.is_vertical_scroll_end)
                self.assertEqual(self.store.task('t-design')['status'], 'needs_review')
                command.assert_not_called()

    async def test_open_qa_dialog_cannot_review_after_worker_finishes_repair(self):
        number = self.store.question('qa', 'QA found issues: repair needed')
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.click('#--content-tab-questions-pane')
            listing = app.query_one('#questions', OptionList)
            listing.highlighted = listing.get_option_index(str(number))
            listing.focus()
            await pilot.press('enter')
            self.store.write("UPDATE chats SET status='running' WHERE id='design'")
            self.store.write("""INSERT INTO runs(id,chat,prompt,kind,status,started)
                                VALUES('repair','design','Repair','chat','running',2)""")
            await app.refresh_state(navigation=True)
            self.store.write("UPDATE runs SET status='finished', ended=3 WHERE id='repair'")
            self.store.write("UPDATE chats SET status='finished' WHERE id='design'")
            with patch('agent_orchestrator.textual_ui.background') as command:
                await pilot.click('#inbox-review')
                await app.workers.wait_for_complete()
                self.assertIn('item changed', str(app.screen.query_one('#action-status').render()))
                command.assert_not_called()

            # A fresh dialog may request review, unless another verdict arrives before reservation.
            await pilot.press('escape')
            listing.focus()
            await pilot.press('enter')
            start = engine.start

            def record_verdict_then_start(store, *args, **kwargs):
                store.write("""INSERT INTO reviews(task,chat,verdict,revision,fingerprint,ts)
                               VALUES('t-design','qa','fail','head','source',4)""")
                return start(store, *args, **kwargs)

            with patch.object(engine, 'start', side_effect=record_verdict_then_start) as reserve, \
                    patch.object(engine.skills, 'resolve', return_value=self.temp.name), \
                    patch.object(engine.subprocess, 'Popen') as launch:
                await pilot.click('#inbox-review')
                await app.workers.wait_for_complete()
                reserve.assert_called_once()
                self.assertIn('item changed', str(app.screen.query_one('#action-status').render()))
                launch.assert_not_called()
                self.assertEqual(len(self.store.chats()), 4)

    async def test_legacy_findings_are_loaded_only_for_the_open_notice(self):
        findings = [dict(severity='high', detail='Last legacy finding')]
        self.store.message('qa', 'agent', json.dumps(dict(verdict='fail', findings=findings)))
        question = 'QA found issues: ' + str(findings[0]) + '. Resume the worker with corrections.'
        self.store.question('qa', question)
        number = self.store.question('qa', question)
        lookups = []
        connect = sqlite3.connect

        def trace_connect(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(lambda sql: lookups.append(sql) if "AND role='agent' AND ts<=" in sql else None)
            return db

        app = OverseerApp(self.store, 'lead')
        with patch('agent_orchestrator.textual_ui.sqlite3.connect', side_effect=trace_connect):
            async with app.run_test(size=(100, 40)) as pilot:
                await app.refresh_state(navigation=True)
                await pilot.click('#--content-tab-questions-pane')
                await app.refresh_state(navigation=True)
                self.assertEqual(lookups, [])
                listing = app.query_one('#questions', OptionList)
                listing.highlighted = listing.get_option_index(str(number))
                listing.focus()
                await pilot.press('enter')
                self.assertIn('Finding 1\nseverity: high\ndetail: Last legacy finding',
                              str(app.screen.query_one('#inbox-detail Static').render()))
                await app.refresh_state(navigation=True)
                self.assertEqual(len(lookups), 1)

    async def test_closed_verification_notice_cannot_run_a_check(self):
        number = self.store.one("SELECT id FROM inbox WHERE question LIKE 'Review required:%'")['id']
        app = OverseerApp(self.store, 'lead')
        with patch('agent_orchestrator.textual_ui.background') as command:
            async with app.run_test(size=(110, 42)) as pilot:
                await pilot.click('#--content-tab-questions-pane')
                listing = app.query_one('#questions', OptionList)
                listing.highlighted = listing.get_option_index(str(number))
                listing.focus()
                await pilot.press('enter')
                self.assertFalse(app.screen.query('#inbox-dismiss'))
                self.assertFalse(app.screen.query('#inbox-answer'))
                app.screen.query_one(Input).value = 'python3 -V'
                self.store.write('UPDATE inbox SET closed=1 WHERE id=?', (number,))
                await pilot.click('#inbox-check')
                await pilot.pause()
                self.assertIn('item changed', str(app.screen.query_one('#action-status').render()))
                command.assert_not_called()
                self.assertEqual(self.store.task('t-design')['status'], 'needs_review')

    async def test_inbox_rejects_check_and_review_closed_after_dialog_reread(self):
        app = OverseerApp(self.store, 'lead')
        async with app.run_test(size=(110, 42)) as pilot:
            await pilot.click('#--content-tab-questions-pane')
            for action in ('check', 'review'):
                with self.subTest(action=action):
                    self.store.write("UPDATE tasks SET status='needs_review' WHERE id='t-design'")
                    number = self.store.question('design', 'Review required: run checks and QA.')
                    await app.refresh_state(navigation=True)
                    listing = app.query_one('#questions', OptionList)
                    listing.highlighted = listing.get_option_index(str(number))
                    listing.focus()
                    await pilot.press('enter')
                    app.screen.query_one(Input).value = 'false'
                    original = features.locked if action == 'check' else engine.start

                    def finish_before_reservation(store, *args, **kwargs):
                        other = Store(store.root)
                        try:
                            other.write("UPDATE tasks SET status='verified' WHERE id='t-design'")
                            other.write('UPDATE inbox SET closed=1 WHERE id=?', (number,))
                        finally:
                            other.close()
                        return original(store, *args, **kwargs)

                    with patch.object(features if action == 'check' else engine,
                                      'locked' if action == 'check' else 'start', side_effect=finish_before_reservation), \
                            patch.object(engine.skills, 'resolve', return_value=self.temp.name), \
                            patch.object(engine.subprocess, 'run') as run, patch.object(engine.subprocess, 'Popen') as launch:
                        await pilot.click('#inbox-' + action)
                        await app.workers.wait_for_complete()
                        self.assertIn('item changed', str(app.screen.query_one('#action-status').render()))
                        run.assert_not_called()
                        launch.assert_not_called()
                    self.assertEqual(self.store.task('t-design')['status'], 'verified')
                    self.assertEqual(self.store.rows('SELECT * FROM checks'), [])
                    self.assertEqual(len(self.store.chats()), 4)
                    await pilot.press('escape')

    def test_inbox_check_discards_result_if_notice_closes_during_execution(self):
        number = self.store.one("SELECT id FROM inbox WHERE question LIKE 'Review required:%'")['id']

        def certify_during_check(argv, **kwargs):
            self.store.write("UPDATE tasks SET status='verified' WHERE id='t-design'")
            self.store.write('UPDATE inbox SET closed=1 WHERE id=?', (number,))
            return subprocess.CompletedProcess(argv, 1, stdout='failed')

        with patch.object(engine, 'fingerprint', return_value=('head', 'source')), \
                patch.object(engine.subprocess, 'run', side_effect=certify_during_check) as run:
            with self.assertRaisesRegex(ValueError, 'item changed'):
                commands.execute(self.store, 'lead', '/verify t-design false', inbox_id=number)
            run.assert_called_once()
        self.assertEqual(self.store.task('t-design')['status'], 'verified')
        self.assertEqual(self.store.rows('SELECT * FROM checks'), [])

    async def test_activity_categories_are_readable_as_plain_text(self):
        for role in ('error', 'check'):
            self.store.message('design', role, role + ' detail')
        app = OverseerApp(self.store, 'design', demo=True)
        async with app.run_test(size=(80, 46)) as pilot:
            await pilot.click('#--content-tab-activity')
            await pilot.pause()
            lines = [line.text.strip() for line in app.query_one('#agent-log', RichLog).lines]
            for label in ('Agent reply', 'Action', 'Check result', 'Failure'):
                self.assertIn(label, lines)

    async def test_clear_cutoff_updates_view_without_deleting_history(self):
        from agent_orchestrator.lead_chat import clear
        app = OverseerApp(self.store, 'lead', demo=True)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause()
            before = self.store.transcript('lead')
            clear(self.store, 'lead')
            await app.refresh_state(navigation=True)
            self.assertEqual(app.messages['lead'], [])
            self.assertEqual(self.store.transcript('lead'), before)
            self.store.message('lead', 'agent', 'After clearing')
            await app.refresh_state(navigation=True)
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
            await app.refresh_state(navigation=True)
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
                inbox = app.query_one('#questions', OptionList)
                prompts = ' '.join(str(inbox.get_option_at_index(i).prompt) for i in range(inbox.option_count))
                self.assertIn('Alpha decision?', prompts)
                self.assertNotIn('archived', prompts)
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
                prompts = ' '.join(str(inbox.get_option_at_index(i).prompt) for i in range(inbox.option_count))
                self.assertIn('archived', prompts)
                self.assertNotIn('Alpha decision', prompts)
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
        app = OverseerApp(self.store, 'lead')
        with patch('agent_orchestrator.textual_ui.background') as retry:
            async with app.run_test(size=(140, 45)) as pilot:
                composer = app.query_one(Composer)
                composer.load_text('Preserve this draft')
                await pilot.click('#--content-tab-questions-pane')
                listing = app.query_one('#questions', OptionList)
                listing.highlighted = listing.get_option_index(str(notice['id']))
                listing.focus()
                await pilot.press('enter')
                detail = str(app.screen.query_one('#inbox-detail Static').render())
                self.assertIn(f'/retry {queued}', detail)
                self.assertNotIn(f"/answer {notice['id']} ", detail)
                await pilot.click('#inbox-retry')
                await app.workers.wait_for_complete()
                retry.assert_called_once()
                self.assertEqual(retry.call_args.args, (app.root, 'lead', f'/retry {queued}'))
                self.assertEqual(composer.text, 'Preserve this draft')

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
            await app.refresh_state(navigation=True)
            await pilot.click('#--content-tab-activity')
            await pilot.pause()
            self.assertTrue(any('New hidden message' in line.text for line in log.lines))
            await pilot.resize_terminal(100, 35)
            await pilot.pause()
            await app.refresh_state(navigation=True)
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
            await app.open_agent(AgentCard.Open('review-1'))
            self.assertIn('review-1', app.cards)
            await wait_for_log_row(pilot, log, 'Full second finding')
            await pilot.press('escape')
            await pilot.click(app.history['design'])
            for id_ in ('qa', 'review-0'):
                write("""INSERT INTO runs(id,chat,prompt,kind,status,started)
                         VALUES(?,?,'','review:t-design','running',?)""", ('r-' + id_, id_, created + 10))
            await app.refresh_state(navigation=True)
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
            await app.refresh_state(navigation=True)
            self.assertIn('qa', app.cards)
            self.assertIn('Working', heading.render().plain)
            write("UPDATE runs SET status='finished',ended=? WHERE id='old-run'", (start + 2,))
            write("""INSERT INTO reviews(task,chat,verdict,revision,fingerprint,ts)
                     VALUES('t-design','qa','fail','abc','fingerprint',?)""", (start + 2,))
            evidence = self.store.rows('SELECT * FROM reviews')
            await app.refresh_state(navigation=True)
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
            await app.refresh_state(navigation=True)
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
                await app.refresh_state(navigation=True)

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
