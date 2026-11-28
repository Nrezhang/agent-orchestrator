"""Render the terminal workspace at real terminal sizes using synthetic data."""

import curses
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from agent_orchestrator import demo, tui
from agent_orchestrator.store import Store


class Canvas:
    def __init__(self, height, columns):
        self.height, self.columns = height, columns
        self.frames = []
        self.erase()

    def getmaxyx(self):
        return self.height, self.columns

    def erase(self):
        self.cells = [[' '] * self.columns for _ in range(self.height)]

    def addstr(self, y, x, text, attr=0):
        assert 0 <= y < self.height
        assert 0 <= x and x + tui.width(text) <= self.columns
        for char in text:
            if not tui.width(char):
                continue
            self.cells[y][x] = char
            x += tui.width(char)

    def refresh(self):
        self.frames.append('\n'.join(''.join(row).rstrip() for row in self.cells))

    def move(self, y, x):
        assert 0 <= y < self.height and 0 <= x < self.columns

    def keypad(self, value):
        pass

    def timeout(self, value):
        pass


def render(store, height=36, columns=120, selected='frontend', keys=None):
    canvas = Canvas(height, columns)
    with patch.object(tui.curses, 'raw'), patch.object(tui.curses, 'curs_set'), patch.object(tui.curses, 'has_colors', return_value=False), patch.object(tui, 'read_input', side_effect=(keys or [['\x11']])):
        tui.screen(canvas, store, selected, True)
    return canvas


class TerminalWorkspace(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='workspace-ui-')
        self.store = Store(Path(self.temp.name))
        demo.seed(self.store)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_wide_layout_keeps_main_chat_and_agent_details_visible(self):
        frame = render(self.store, 40, 160).frames[-1]
        for label in ('Chat with Lead', 'Your team', '┌', '└', 'Message Lead:'):
            self.assertIn(label, frame)
        self.assertEqual(frame.splitlines()[6][80], '│')
        self.assertIn('Working', frame)

    def test_render_does_not_run_worktree_verification_in_input_loop(self):
        self.store.write("UPDATE tasks SET status='verified' WHERE id='t-design'")
        with patch.object(self.store, 'snapshot', side_effect=AssertionError('UI must not hash worktrees')):
            frame = render(self.store, 40, 160, selected='design').frames[-1]
        self.assertIn('Checks passed (recorded)', frame)

    def test_running_agents_stay_visible_above_history_in_the_right_pane(self):
        for n in range(12):
            status = 'finished' if n < 7 else 'running'
            name = f'Worker {n:02}'
            self.store.write(
                """INSERT INTO chats(id,project,name,role,cwd,status,created,updated,skill,skill_path)
                VALUES(?,?,?,?,?,?,?,?,'','')""",
                (name, 'p-demo', name, 'worker', '/example/launchpad', status, 10**10 + n, 1),
            )
        frame = render(self.store, 80, 120, selected='lead').frames[-1]
        rows = frame.splitlines()
        self.assertIn('Chat with Lead', rows[3][:50])
        self.assertIn('Your team  /  6 working', rows[3][52:])
        self.assertIn('Message Lead:', rows[74][:60])
        for n in range(7, 12):
            self.assertTrue(any(f'Worker {n:02}' in row[52:] for row in rows))
        self.assertLess(frame.index('Worker 11'), frame.index('Worker 00'))

    def test_compact_layout_switches_panes_and_survives_resizing_sizes(self):
        for height, columns in ((24, 80), (16, 66), (36, 120)):
            canvas = render(self.store, height, columns, keys=[['\t'], ['\x11']])
            self.assertIn('Chat with Lead', canvas.frames[0])
            self.assertIn('Your team', canvas.frames[-1])
            if columns < 110:
                self.assertNotIn('Message Lead:', canvas.frames[-1])
                self.assertIn('Tab returns', canvas.frames[-1])

    def test_inspecting_worker_keeps_messages_addressed_to_lead(self):
        with patch.object(tui.concurrent.futures, 'ThreadPoolExecutor') as pool:
            render(self.store, keys=[list('/tasks\n'), ['\x11']])
        self.assertEqual(pool.return_value.submit.call_args.args[2:], ('lead', '/tasks'))

    def test_project_drafts_survive_switching_and_send_to_correct_lead(self):
        self.store.write("INSERT INTO projects VALUES(?,?,?)", ('other', '/example/z-project', 'z-project'))
        self.store.write("INSERT INTO chats(id,project,name,role,skill,skill_path,cwd,created,updated) VALUES(?,?,?,?,?,?,?,?,?)", ('other-lead', 'other', 'Lead', 'lead', 'find-skills', '', '/example/z-project', 1, 1))
        with patch.object(tui.concurrent.futures, 'ThreadPoolExecutor') as pool:
            render(self.store, selected='qa', keys=[list('/tasks') + ['\x0e', '\x10', '\n'], ['\x11']])
        self.assertEqual(pool.return_value.submit.call_args.args[2:], ('lead', '/tasks'))

    def test_reviewer_uses_worker_task_and_missing_criteria_are_explicit(self):
        reviewer = self.store.chat('qa')
        task = tui.task_for(self.store.tasks(), reviewer)
        self.assertEqual(task['id'], 't-design')
        sections = dict(tui.detail_sections(reviewer, dict(task, definition_of_done=''), [], 'Check: not recorded'))
        self.assertIn('Not recorded separately', sections['DEFINITION OF DONE'])
        self.assertEqual(sections['APPROACH & PROGRESS'], 'No progress update yet.')

    def test_open_and_back_preserve_lead_composer(self):
        self.store.message('frontend', 'tool', 'Live worker activity')
        canvas = render(self.store, keys=[['\t', '\n'], ['\x1b'], ['\x11']])
        self.assertIn('Activity /', canvas.frames[1])
        self.assertIn('Activity details hidden', canvas.frames[1])
        self.assertIn('Message Lead:', canvas.frames[1])
        self.assertIn('┌', canvas.frames[2])
        self.assertNotIn('Activity /', canvas.frames[2])

    def test_click_card_and_back(self):
        with patch.object(tui.curses, 'getmouse', side_effect=[
            (0, 65, 7, 0, curses.BUTTON1_CLICKED),
            (0, 65, 4, 0, curses.BUTTON1_CLICKED),
        ]):
            canvas = render(self.store, keys=[[curses.KEY_MOUSE], [curses.KEY_MOUSE], ['\x11']])
        self.assertIn('Activity /', canvas.frames[1])
        self.assertIn('┌', canvas.frames[2])

    def test_typing_and_deleting_do_not_reformat_history(self):
        with patch.object(tui, 'transcript_lines', wraps=tui.transcript_lines) as formatter, patch.object(tui.time, 'monotonic', return_value=10):
            canvas = render(self.store, keys=[['a'], ['b'], ['\x7f'], ['\x11']])
        self.assertEqual(formatter.call_count, 1)
        self.assertIn('Message Lead: a', canvas.frames[-1])

    def test_cached_transcript_refreshes_for_new_agent_output(self):
        now = [10.0]
        calls = [0]
        def keys(*args):
            calls[0] += 1
            if calls[0] == 1:
                self.store.message('lead', 'agent', 'Fresh live response')
                now[0] += 1
                return []
            return ['\x11']
        canvas = Canvas(36, 120)
        with patch.object(tui.curses, 'raw'), patch.object(tui.curses, 'curs_set'), patch.object(tui.curses, 'has_colors', return_value=False), patch.object(tui.time, 'monotonic', side_effect=lambda: now[0]), patch.object(tui, 'read_input', side_effect=keys):
            tui.screen(canvas, self.store, 'frontend', True)
        self.assertNotIn('Fresh live response', canvas.frames[0])
        self.assertIn('Fresh live response', canvas.frames[-1])

    def test_selected_card_and_actual_parent_are_visible(self):
        frame = render(self.store, 50, 160, selected='qa').frames[-1]
        self.assertIn('Selected', frame)
        self.assertIn('Reviewing: Design the workspace', frame)
        self.assertIn('Working', frame)
        self.assertIn('Navigation is implemented', frame)

    def test_summary_hides_logs_and_raw_toggle_restores_them(self):
        payload = '#!/usr/bin/env bash\nterraform apply\n' + 'command output\n' * 40
        self.store.message('lead', 'tool', payload)
        self.store.message('lead', 'desk', 'Nothing deployed, merged, or pushed.')
        canvas = render(self.store, keys=[['\x12'], ['\x12'], ['\x11']])
        self.assertNotIn('command output', canvas.frames[0])
        self.assertIn('Your changes are still local', canvas.frames[0])
        self.assertIn('command output', canvas.frames[1])
        self.assertNotIn('command output', canvas.frames[2])
        self.assertEqual(self.store.transcript('lead')[-2]['text'], payload)

    def test_review_json_is_readable_in_cards_and_conversation(self):
        self.store.message('qa', 'agent', '{"verdict":"fail","findings":["Keyboard focus is missing"]}')
        canvas = render(self.store, height=50, columns=160, selected='qa', keys=[['\x0f'], ['\x11']])
        self.assertIn('Changes needed', canvas.frames[0])
        self.assertNotIn('"verdict"', canvas.frames[0])
        self.assertIn('Keyboard focus is missing', canvas.frames[1])
        self.assertNotIn('find-bugs', canvas.frames[0])

    def test_long_messages_are_bounded_without_losing_original(self):
        body = 'A long progress update. ' * 100
        self.assertLessEqual(len(tui.brief(body, 40)), 6)
        self.assertIn('full message', tui.brief(body, 40)[-1])
        self.assertNotIn('terraform', ' '.join(tui.brief('```bash\nterraform apply\n```', 60)))

    def test_conversation_view_shows_latest_messages(self):
        self.store.message('frontend', 'agent', 'Latest navigation progress marker')
        canvas = render(self.store, keys=[['\x0f'], ['\x11']])
        self.assertIn('Activity /', canvas.frames[-1])
        self.assertIn('Latest navigation progress marker', canvas.frames[-1])


if __name__ == '__main__':
    unittest.main()
