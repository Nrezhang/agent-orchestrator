"""Real widget interactions against disposable ledgers; no live providers."""
import asyncio
import json
import sqlite3
import subprocess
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

    async def test_keyboard_decision_and_grouped_project_check(self):
        number = self.store.one("SELECT inbox_id FROM lead_questions WHERE id='q-demo'")['inbox_id']
        for task in self.store.tasks() + self.store.tasks()[:1]:
            self.store.question('lead', f"Checks need configuration or attention for {task['title']}: "
                                "Configure this project's check in Lead with /feature-check COMMAND [ARGS]",
                                task_id=task['id'])
        app = OverseerApp(self.store, 'lead')
        with patch('agent_orchestrator.engine.start', return_value='fake-run') as start:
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
                    await app.refresh_state()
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
                    await app.refresh_state()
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
            with self.assertRaisesRegex(ValueError, 'no longer awaiting'):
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
        self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (number,))['answer'], 'First reply')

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
                await app.refresh_state()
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
                await app.refresh_state()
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
            await app.refresh_state()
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
                await app.refresh_state()
                await pilot.click('#--content-tab-questions-pane')
                await app.refresh_state()
                self.assertEqual(lookups, [])
                listing = app.query_one('#questions', OptionList)
                listing.highlighted = listing.get_option_index(str(number))
                listing.focus()
                await pilot.press('enter')
                self.assertIn('Finding 1\nseverity: high\ndetail: Last legacy finding',
                              str(app.screen.query_one('#inbox-detail Static').render()))
                await app.refresh_state()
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
                    await app.refresh_state()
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
