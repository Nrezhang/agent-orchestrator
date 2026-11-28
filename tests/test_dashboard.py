"""Dashboard endpoints without network dependencies; optional real HTTP smoke."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from agent_orchestrator import demo, web, tui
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

    def request(self, path, host="127.0.0.1:4780", monitor_limits=False):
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
            web.serve(self.root / "state", 4780, monitor_limits=monitor_limits)
        return response

    def test_live_snapshot_includes_cached_account_limits_without_provider_call(self):
        limits = {'status': 'ready', 'windows': [{'name': 'codex', 'window_minutes': 300,
                                                'remaining_percent': 75}], 'updated_at': 1}
        with patch('agent_orchestrator.web.account_limits', return_value=limits) as read:
            snapshot = json.loads(self.request('/api/state', monitor_limits=True)['body'])
        read.assert_called_once_with()
        self.assertEqual(snapshot['usage']['account_limits'], limits)

    def test_terminal_feedback_is_readable(self):
        self.assertEqual(tui.conversation_label({"name": "Lead", "skill": "find-skills"}), "Lead")
        self.assertEqual(tui.desk_text("Started r-123"), "")
        self.assertEqual(tui.desk_text("0 tasks added. /tasks to inspect; /dispatch TASK_ID to run."), "")
        self.assertEqual(tui.desk_text('{"find-skills":"/fixture/SKILL.md"}'), "Available skills: find-skills")
        self.assertEqual(tui.desk_text("Review required"), "Review required")
        self.assertEqual(tui.agent_text('{"summary":"Repository explanation", "tasks":[]}'), "Repository explanation")
        self.assertIn("• Build UI", tui.agent_text('{"summary":"Plan", "tasks":[{"title":"Build UI"}]}'))
        self.assertEqual(tui.agent_text("Normal prose"), "Normal prose")

    def test_snapshot_and_transcript_share_the_ledger(self):
        response = self.request("/api/state")
        self.assertEqual(response["status"], 200)
        snapshot = json.loads(response["body"])
        self.assertEqual(len(snapshot["chats"]), 4)
        self.assertEqual(snapshot["graph"][0]["id"], "lead")
        review = next(c for c in snapshot["graph"] if c["id"] == "qa")
        self.assertEqual(review["graph_parent"], "design")
        self.assertIn("Reviewing", review["activity"])
        self.assertEqual(len(snapshot["inbox"]), 2)
        self.assertEqual([item['kind'] for item in snapshot['inbox']], ['decision', 'verification'])
        self.assertEqual(snapshot['inbox'][0]['context'], 'Build project navigation')
        self.assertEqual(snapshot['inbox'][1]['command'], '/verify t-design YOUR_CHECK_COMMAND')
        transcript = json.loads(self.request("/api/chat?id=lead")["body"])
        self.assertTrue(any(message["role"] == "you" for message in transcript))
        self.assertEqual(response["headers"]["Cache-Control"], "no-store")

    def test_terminal_and_dashboard_retire_only_the_finished_team(self):
        from agent_orchestrator import features
        from agent_orchestrator.textual_ui import read_state

        root = self.root / "state"
        store = Store(root)
        self.addCleanup(store.close)
        for fid, number in [('design-feature', 1), ('second-feature', 2)]:
            store.write("""INSERT INTO features(id,project,title,prompt,base,target_branch,branch,
                review_skill,status,pr,created,updated) VALUES(?,'p-demo',?,'','base','main',?,
                'qa','pr_open',?,0,0)""", (fid, fid, fid, f'https://github.com/Test/Repo/pull/{number}#discussion_r123'))
        for chat, parent, role in [('integration', 'lead', 'worker'), ('integration-qa', 'integration', 'reviewer')]:
            store.write("""INSERT INTO chats(id,project,parent,name,role,skill,skill_path,cwd,status,created,updated)
                VALUES(?,'p-demo',?,?,?,'qa','','','finished',0,0)""", (chat, parent, chat, role))
        store.write("""INSERT INTO tasks(id,project,chat,title,prompt,skill,skill_path,status,created,updated)
            VALUES('integrate','p-demo','integration','Integration','','qa','','verified',0,0)""")
        store.write("UPDATE features SET integration_task='integrate' WHERE id='design-feature'")
        store.write("UPDATE tasks SET feature='design-feature',status='verified' WHERE chat='design'")
        store.write("UPDATE tasks SET feature='second-feature',status='verified' WHERE chat='frontend'")
        store.write("UPDATE chats SET status='finished' WHERE id='frontend'")
        store.write("UPDATE runs SET status='finished' WHERE chat='frontend'")
        store.write("UPDATE lead_questions SET status='answered' WHERE worker='frontend'")
        store.message('integration-qa', 'agent', 'Retained review')
        url = 'https://github.com/test/repo/pull/1'
        def assert_views(ids):
            self.assertEqual({c['id'] for c in read_state(root, 'integration-qa', {})['chats']}, ids)
            dashboard = json.loads(self.request('/api/state')['body'])
            self.assertEqual({c['id'] for c in dashboard['graph']}, ids)
        all_ids = {'lead', 'frontend', 'design', 'qa', 'integration', 'integration-qa'}
        with patch.object(features, 'gh', side_effect=ValueError('PR not found')):
            with self.assertRaises(ValueError):
                features.refresh_pr(store, url)
        assert_views(all_ids)
        store.write("UPDATE pull_requests SET attempted=0")
        with patch.object(features, 'gh', return_value='{"state":"OPEN"}'):
            features.refresh_pr(store, url)
        assert_views(all_ids)
        store.write("UPDATE pull_requests SET attempted=0")
        store.write("UPDATE tasks SET status='needs_review' WHERE id='integrate'")
        store.write("""INSERT INTO lead_questions(id,worker,lead,question,status,created)
                VALUES('q-review','integration-qa','lead','Which target?','awaiting_user',0)""")
        with patch.object(features, 'gh', return_value='{"state":"CLOSED"}'):
            features.refresh_pr(store, url)
        with patch.object(features, 'gh', side_effect=AssertionError('lookup during rendering')):
            assert_views({'lead', 'frontend', 'integration-qa'})
            store.write("UPDATE lead_questions SET status='answered' WHERE id='q-review'")
            assert_views({'lead', 'frontend'})
            for phase in ('integrating', 'publishing'):
                store.write("UPDATE features SET status=? WHERE id='design-feature'", (phase,))
                assert_views({'lead', 'frontend', 'integration'})
            store.write("UPDATE features SET status='closed' WHERE id='design-feature'")
            store.write("UPDATE chats SET status='running' WHERE id='integration-qa'")
            assert_views({'lead', 'frontend', 'integration-qa'})
        store.write("""INSERT INTO reviews(task,chat,verdict,revision,fingerprint,ts)
            VALUES('integrate','integration-qa','fail','head','source',0)""")
        evidence = store.rows('SELECT * FROM reviews')
        for chat_status in ('failed', 'interrupted'):
            store.write("UPDATE chats SET status=? WHERE id IN ('design','qa','integration','integration-qa')",
                        (chat_status,))
            store.write("UPDATE tasks SET status='blocked' WHERE id IN ('t-design','integrate')")
            for pr_state in ('OPEN', 'MERGED', 'CLOSED'):
                with self.subTest(chat_status=chat_status, pr_state=pr_state):
                    store.write("UPDATE pull_requests SET attempted=0")
                    with patch.object(features, 'gh', return_value=json.dumps({'state': pr_state})):
                        features.refresh_pr(store, url)
                    assert_views(all_ids if pr_state == 'OPEN' else {'lead', 'frontend'})
                    self.assertEqual(store.task('t-design')['status'], 'blocked')
                    self.assertEqual(store.rows('SELECT * FROM reviews'), evidence)
        transcript = json.loads(self.request('/api/chat?id=integration-qa')['body'])
        self.assertEqual(transcript[-1]['text'], 'Retained review')

    def test_member_remains_in_both_views_until_configured_check_exits(self):
        from agent_orchestrator import engine, features, lead_actions
        from agent_orchestrator.textual_ui import read_state

        store = Store(self.root / 'state')
        self.addCleanup(store.close)
        url = 'https://github.com/test/repo/pull/1'
        store.write("""INSERT INTO features(id,project,title,prompt,base,target_branch,branch,review_skill,
            pr,created,updated) VALUES('f','p-demo','Design','','base','main','branch','qa',?,0,0)""", (url,))
        store.write("UPDATE tasks SET feature='f',status='needs_review' WHERE chat='design'")
        features.configure_check(store, 'p-demo', ['check-design'])

        def visible():
            terminal = read_state(store.root, 'design', {})
            graph = json.loads(self.request('/api/state')['body'])['graph']
            return [any(c['id'] == 'design' for c in chats) for chats in (terminal['chats'], graph)]

        def check(*args, **kwargs):
            with patch.object(features, 'gh', return_value='{"state":"CLOSED"}'):
                features.refresh_pr(store, url)
            self.assertEqual(visible(), [True, True])
            return subprocess.CompletedProcess(args[0], 0, 'passed')

        with patch.object(engine, 'fingerprint', return_value=('head', 'source')), \
                patch.object(engine.subprocess, 'run', side_effect=check) as command:
            lead_actions.after_worker(store, 't-design')
        command.assert_called_once()
        self.assertEqual(visible(), [False, False])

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

    @unittest.skipUnless(shutil.which('node'), 'Node is needed to check dashboard JavaScript')
    def test_browser_selection_follows_retired_agent_to_project_lead(self):
        script = web.HTML.split('function reconcileSelection()', 1)[1].split('function goBack()', 1)[0]
        checks = """
const assert=require('node:assert/strict'), project='second';
const state={graph:[{id:'unrelated',project:'first',role:'lead'},
                    {id:'local',project:'second',role:'lead'}]};
let opened='retired',selected=opened,detailSignature='old';
assert.equal(reconcileSelection(),true);
assert.deepEqual([opened,selected,detailSignature],['local','local','']);
assert.equal(reconcileSelection(),false);
"""
        subprocess.run(['node', '-e', 'function reconcileSelection()' + script + checks], check=True)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed to check dashboard JavaScript')
    def test_usage_footer_does_not_present_missing_or_partial_cost_as_total(self):
        script = web.HTML.split('<script>', 1)[1].split('</script>', 1)[0]
        # Run the formatter from the served asset, without a browser or live ledger.
        formatter = script[script.index('function usageText('):script.index('const taskFor=')]
        checks = '''
const assert=require('node:assert/strict');
assert.match(usageText({input_tokens:10,output_tokens:3}), /Est. cost unavailable/);
assert.match(usageText({}), /Account limits unavailable/);
assert.match(usageText({estimated_cost:0,priced_runs:1,runs:1}), /Est. \\$0.0000/);
assert.match(usageText({estimated_cost:1.25,priced_runs:1,runs:2}), /1\\/2 runs priced/);
'''
        checks += "assert.match(usageText({account_limits:{status:'stale',windows:[{name:'codex',window_minutes:300,remaining_percent:75},{name:'codex',window_minutes:10080,remaining_percent:40}]}}), /codex 5h 75% left.*codex 7d 40% left.*stale/);"
        result = subprocess.run(['node', '-e', formatter + checks], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('<footer id="usage"', web.HTML)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed to check dashboard JavaScript')
    def test_dashboard_counts_share_the_selected_project_scope(self):
        script = web.HTML.split('<script>', 1)[1].split('</script>', 1)[0]
        summary = script[script.index('function updateSummary('):script.index('function render(')]
        checks = '''
const assert=require('node:assert/strict'), nodes={};
const $=id=>nodes[id]||(nodes[id]={}), status=c=>c.status;
const project='p',state={graph:[{project:'p',status:'finished'},{project:'other',status:'running'}],
inbox:[{project:'p',kind:'review'},{project:'other',kind:'decision'}],
tasks:[{project:'p',status:'needs_review'},{project:'other',status:'needs_review'}]};
updateSummary();
assert.equal(nodes['#attention'].textContent,'0 decisions · 1 notices');
assert.equal(nodes['#stats'].textContent,'1 agents · 0 running · 0 blocked · 1 tasks awaiting verification');
'''
        result = subprocess.run(['node', '-e', summary + checks], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_inbox_distinguishes_old_messages_reviews_and_errors_from_decisions(self):
        from agent_orchestrator.inbox import present
        chats = [{'id': 'lead', 'name': 'Lead', 'role': 'lead', 'project': 'p'},
                 {'id': 'worker', 'name': 'Backend', 'role': 'worker', 'project': 'p'},
                 {'id': 'qa', 'name': 'QA', 'role': 'reviewer', 'parent': 'worker', 'project': 'p'}]
        tasks = [{'id': 't-backend', 'chat': 'worker', 'title': 'Backend API'}]
        items = [{'id': 1, 'chat': 'lead', 'question': 'Old planning blocker'},
                 {'id': 2, 'chat': 'qa', 'question': 'QA found issues: Missing test'},
                 {'id': 3, 'chat': 'worker', 'question': 'Run failed: unavailable\nDetails'},
                 {'id': 4, 'chat': 'lead', 'question': 'Which behavior?'}]
        questions = [{'status': 'awaiting_user', 'inbox_id': 4, 'worker': 'worker'}]
        result = present(items, chats, tasks, questions)
        self.assertEqual([i['kind'] for i in result], ['notice', 'review', 'error', 'decision'])
        self.assertEqual(result[0]['command'], '/dismiss 1')
        self.assertEqual(result[1]['context'], 'Backend API')
        self.assertEqual(result[1]['command'], '/review t-backend')
        self.assertEqual(result[2]['summary'], 'Run failed: unavailable')
        self.assertEqual(result[2]['detail'], items[2]['question'])
        self.assertEqual(result[3]['project'], 'p')
        self.assertNotIn('kind', items[0])
        long_message = dict(items[0], question='Original ' * 1000)
        rendered = present([long_message], chats, tasks, questions)[0]
        self.assertLessEqual(len(rendered['summary']), 400)
        self.assertEqual(rendered['detail'], long_message['question'])

    def test_real_localhost_server(self):
        env = dict(os.environ, AGENT_ORCHESTRATOR_HOME=str(self.root / "state"), PATH='')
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
