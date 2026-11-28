"""Read-only account telemetry through a fake local app-server, never a provider."""

import json
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from agent_orchestrator import engine


class AccountLimits(unittest.TestCase):
    def test_stdio_handshake_and_only_read_request(self):
        script = '''
import json, sys
first = json.loads(sys.stdin.readline())
assert first['method'] == 'initialize'
print(json.dumps({'id': 0, 'result': {}}), flush=True)
assert json.loads(sys.stdin.readline())['method'] == 'initialized'
request = json.loads(sys.stdin.readline())
assert request['method'] == 'account/rateLimits/read'
print(json.dumps({'id': 1, 'result': {'rateLimits': {'primary': {
    'usedPercent': 25, 'windowDurationMins': 300, 'resetsAt': 1800000000
}}}}), flush=True)
sys.stdin.read()
'''
        popen = subprocess.Popen
        processes = []

        def fake(argv, **kwargs):
            self.assertEqual(argv, ['codex', 'app-server', '--stdio'])
            process = popen([sys.executable, '-u', '-c', script], **kwargs)
            processes.append(process)
            return process

        with patch.object(engine.subprocess, 'Popen', side_effect=fake):
            windows = engine.read_account_limits(timeout=2)
        self.assertEqual(windows, [{'name': 'codex', 'used_percent': 25,
                                   'remaining_percent': 75, 'window_minutes': 300,
                                   'resets_at': 1800000000}])
        self.assertIsNotNone(processes[0].poll())

    def test_timeout_stops_server(self):
        popen = subprocess.Popen
        processes = []

        def fake(argv, **kwargs):
            process = popen([sys.executable, '-c', 'import time; time.sleep(10)'], **kwargs)
            processes.append(process)
            return process

        with patch.object(engine.subprocess, 'Popen', side_effect=fake):
            with self.assertRaisesRegex(ValueError, 'timed out'):
                engine.read_account_limits(timeout=0.05)
        self.assertIsNotNone(processes[0].poll())

    def test_multiple_buckets_and_invalid_values(self):
        result = {'accountId': 'private', 'rateLimitsByLimitId': {
            'codex': {'primary': {'usedPercent': 110}, 'secondary': {'usedPercent': True}},
            'other': {'limitName': 'Other', 'primary': {'usedPercent': 3, 'resetsAt': 'invalid'}},
        }}
        windows = engine.account_limit_windows(result)
        self.assertEqual([window['remaining_percent'] for window in windows], [0, 97])
        self.assertNotIn('private', json.dumps(windows))
        self.assertIsNone(windows[1]['resets_at'])
        self.assertEqual(engine.account_limit_windows({'rateLimits': None}), [])

    def test_refresh_is_nonblocking_cached_and_marks_failure_stale(self):
        release = threading.Event()
        entered = threading.Event()

        def reader():
            entered.set()
            release.wait(timeout=2)
            return [{'name': 'codex', 'remaining_percent': 80}]

        cache = {'status': 'loading', 'windows': [], 'updated_at': None}
        with patch.object(engine, '_limits_cache', cache), \
                patch.object(engine, '_limits_attempted', None), \
                patch.object(engine, '_limits_refreshing', False), \
                patch.object(engine, 'read_account_limits', side_effect=reader) as read:
            self.assertEqual(engine.account_limits()['status'], 'loading')
            self.assertTrue(entered.wait(timeout=1))
            self.assertEqual(engine.account_limits()['status'], 'loading')
            release.set()
            deadline = time.monotonic() + 2
            while engine._limits_refreshing and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertEqual(engine.account_limits()['status'], 'ready')
            self.assertEqual(read.call_count, 1)
            read.side_effect = ValueError('unavailable')
            engine._refresh_account_limits()
            self.assertEqual(engine.account_limits()['status'], 'stale')
            self.assertEqual(cache['windows'][0]['remaining_percent'], 80)


if __name__ == '__main__':
    unittest.main()
