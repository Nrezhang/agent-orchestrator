"""Dashboard endpoints without network dependencies; optional real HTTP smoke."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from agent_orchestrator import demo, web
from agent_orchestrator.store import Store


class Dashboard(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="overseer-web-")
        self.root = Path(self.temp.name)
        store = Store(self.root / "state")
        demo.seed(store)
        store.close()

    def tearDown(self):
        self.temp.cleanup()

    def request(self, path, host="127.0.0.1:4780"):
        response = {"status": None, "headers": {}}

        class Server:
            server_port = 4780

            def __init__(self, address, handler):
                self.handler = handler

            def serve_forever(self):
                handler = self.handler.__new__(self.handler)
                handler.path = path
                handler.headers = {"Host": host}
                handler.wfile = io.BytesIO()
                handler.send_response = lambda status: response.update(status=status)
                handler.send_header = lambda key, value: response["headers"].update({key: value})
                handler.end_headers = lambda: None
                handler.send_error = lambda status: response.update(status=status)
                handler.do_GET()
                response["body"] = handler.wfile.getvalue()

            def server_close(self):
                pass

        with patch("agent_orchestrator.web.ThreadingHTTPServer", Server), patch("builtins.print"):
            web.serve(self.root / "state", 4780)
        return response

    def test_snapshot_and_transcript_share_the_ledger(self):
        response = self.request("/api/state")
        self.assertEqual(response["status"], 200)
        snapshot = json.loads(response["body"])
        self.assertEqual(len(snapshot["chats"]), 4)
        self.assertEqual(len(snapshot["inbox"]), 2)
        transcript = json.loads(self.request("/api/chat?id=lead")["body"])
        self.assertTrue(any(message["role"] == "you" for message in transcript))
        self.assertEqual(response["headers"]["Cache-Control"], "no-store")

    def test_host_and_unknown_chat_are_rejected(self):
        self.assertEqual(self.request("/api/state", "attacker.invalid")["status"], 403)
        self.assertEqual(self.request("/api/chat?id=missing")["status"], 404)
        self.assertEqual(self.request("/missing")["status"], 404)

    def test_html_renders_agent_output_as_text(self):
        response = self.request("/")
        self.assertEqual(response["status"], 200)
        html = response["body"].decode()
        self.assertIn("Agent Orchestrator", html)
        self.assertIn("textContent", html)
        self.assertNotIn("innerHTML", html)

    def test_real_localhost_server(self):
        env = dict(os.environ, AGENT_ORCHESTRATOR_HOME=str(self.root / "state"))
        process = subprocess.Popen([sys.executable, "-m", "agent_orchestrator", "web", "--port", "0"],
                                   env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            line = process.stdout.readline()
            if not line:
                error = process.stderr.read()
                if "Operation not permitted" in error:
                    self.skipTest("Environment forbids binding localhost sockets")
                self.fail(error or "Dashboard failed to start")
            url = line.split()[2]
            try:
                response = urllib.request.urlopen(url + "/api/state", timeout=3)
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, PermissionError):
                    self.skipTest("Environment forbids localhost connections")
                raise
            with response:
                self.assertEqual(len(json.load(response)["chats"]), 4)
        finally:
            process.terminate()
            process.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
