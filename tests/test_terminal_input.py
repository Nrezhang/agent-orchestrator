"""Terminal input bursts and bracketed paste, without a real terminal."""

import curses
import unittest
from unittest.mock import patch, MagicMock

from agent_orchestrator import tui


class Window:
    def __init__(self, keys):
        self.keys = iter(keys)
        self.timeouts = []

    def get_wch(self):
        try:
            return next(self.keys)
        except StopIteration:
            raise curses.error()

    def timeout(self, value):
        self.timeouts.append(value)


class TerminalInput(unittest.TestCase):
    def test_large_paste_is_one_edit_and_does_not_submit(self):
        text = 'Describe this repo\n' + '工作台 ' * 2000 + '\n/run not a command yet'
        win = Window('\x1b[200~' + text + '\x1b[201~')
        self.assertEqual(tui.read_input(win, tui.InputBuffer()), [('paste', text)])
        self.assertEqual(win.timeouts, [0, 20])

    def test_split_delimiters_and_enter_after_paste(self):
        buffer = tui.InputBuffer()
        result = []
        for chunk in ('\x1b[2', '00~one\r\n', 'two\x11\t\x1b[20', '1~\n'):
            result.extend(buffer.feed(chunk))
        self.assertEqual(result, [('paste', 'one\ntwo  '), '\n'])

    def test_unbracketed_burst_and_navigation_keep_order(self):
        keys = list('a' * 5000) + [curses.KEY_LEFT, '\x7f', '\n']
        self.assertEqual(tui.read_input(Window(keys), tui.InputBuffer()), keys)

    def test_oversized_paste_is_bounded_and_next_input_survives(self):
        buffer = tui.InputBuffer()
        events = buffer.feed('\x1b[200~' + 'x' * 20000 + '\x1b[201~z')
        self.assertEqual(events, [('paste', 'x' * 16000), 'z'])
        self.assertFalse(buffer.pasting)

    def test_navigation_burst_updates_selection_without_per_key_redraw(self):
        for navigation, expected in ((['\x0e', '\x0e'], 'c'), (['\x0e', '\x10'], 'a')):
            win, store = MagicMock(), MagicMock()
            win.getmaxyx.return_value = (15, 65)
            store.chats.return_value = [{'id': key, 'status': 'idle', 'role': 'worker', 'project': 'p', 'project_name': 'project'} for key in ('a', 'b', 'c')]
            with patch.object(tui.curses, 'raw'), patch.object(tui.curses, 'curs_set'), patch.object(tui.curses, 'has_colors', return_value=False), patch.object(tui, 'read_input', side_effect=[navigation + ['h', 'i', '\n'], ['\x11']]), patch.object(tui.concurrent.futures, 'ThreadPoolExecutor') as pool:
                tui.screen(win, store, 'a', False)
                self.assertEqual(pool.return_value.submit.call_args.args[2:], (expected, 'hi'))
                self.assertEqual(win.refresh.call_count, 2)

    def test_escape_is_delivered_after_input_timeout(self):
        buffer = tui.InputBuffer()
        self.assertEqual(tui.read_input(Window(['\x1b']), buffer), [])
        self.assertEqual(tui.read_input(Window([]), buffer), ['\x1b'])

    def test_launcher_uses_textual_and_propagates_startup_errors(self):
        with patch('agent_orchestrator.textual_ui.launch', side_effect=RuntimeError('fixture')) as launch:
            with self.assertRaises(RuntimeError):
                tui.launch(None, 'chat', demo=True)
        launch.assert_called_once_with(None, 'chat', True)
