"""Exercise actual Git worktrees and detached runners with a local Codex stub."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_orchestrator import commands, engine, skills, tui
from agent_orchestrator.store import Store, dumps

STUB = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
prompt = sys.stdin.read()
images = [Path(sys.argv[i+1]).read_bytes().hex() for i, arg in enumerate(sys.argv) if arg == "--image"]
Path(os.environ["STUB_TRACE"]).write_text(json.dumps({"argv":sys.argv[1:],"cwd":os.getcwd(),"prompt":prompt,"images":images}))
print(json.dumps({"type":"thread.started","thread_id":"thread-stub"}),flush=True)
if "break the request into" in prompt:
    final = json.dumps({"summary":"One independent task", "tasks":[{"title":"Implement result", "prompt":"Write result.txt", "skill":"implementation"}]})
elif "coordination-only lead" in prompt:
    final = "Prepare a Git repository with an initial commit for worker dispatch."
elif "independent reviewer" in prompt:
    final = json.dumps({"verdict":"pass","findings":[]})
else:
    Path("result.txt").write_text("implemented\\n")
    final = "Implemented. All tests pass."
print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":final}}),flush=True)
if os.environ.get("STUB_MODE") != "incomplete":
    print(json.dumps({"type":"turn.completed","usage":{"input_tokens":100,"cached_input_tokens":20,"output_tokens":10}}),flush=True)
'''


class Workflow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="desk-test-")
        self.root = Path(self.tmp.name)
        self.repo = self.root / "project with spaces"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.repo / ".gitignore").write_text(".agents/\n")
        (self.repo / "README.md").write_text("fixture\n")
        self.git("add", ".")
        self.git("commit", "-m", "fixture")
        self.collection = self.root / "overseer checkout"
        for name in ("find-skills", "implementation", "verification-before-completion"):
            path = self.collection / ".agents/skills" / name
            path.mkdir(parents=True)
            (path / "SKILL.md").write_text(f"---\nname: {name}\n---\nFollow {name} instructions.\n")
        bindir = self.root / "bin"
        bindir.mkdir()
        (bindir / "codex").write_text(STUB)
        (bindir / "codex").chmod(0o755)
        (bindir / "npx").write_text("#!/bin/sh\necho 'Unexpected skills CLI call in fixture' >&2\nexit 1\n")
        (bindir / "npx").chmod(0o755)
        self.env = patch.dict(os.environ, {"AGENT_ORCHESTRATOR_HOME": str(self.root / "state"),
            "AGENT_ORCHESTRATOR_SKILLS_ROOT": str(self.collection),
            "CODEX_HOME": str(self.root / "codex-home"), "HOME": str(self.root / "home"),
            "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
            "STUB_TRACE": str(self.root / "trace.json"), "STUB_MODE": "normal"})
        self.env.start()
        self.store = Store()
        self.project = engine.project(self.store, self.repo)
        self.lead = self.store.one("SELECT * FROM chats WHERE role='lead'")

    def tearDown(self):
        # A finished run can still be starting its next reviewer in engine.pump().
        exited = set()
        while True:
            jobs = [row["id"] for row in self.store.rows("SELECT id FROM runs") if row["id"] not in exited]
            if not jobs:
                break
            for job in jobs:
                pid = self.wait(job)["pid"]
                deadline = time.monotonic() + 15
                while pid:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    if time.monotonic() >= deadline:
                        self.fail("Detached fixture runner did not exit")
                    time.sleep(.02)
                exited.add(job)
        self.store.close()
        self.env.stop()
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, stderr=subprocess.DEVNULL).decode().strip()

    def wait(self, run):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            result = self.store.one("SELECT * FROM runs WHERE id=?", (run,))
            if result["status"] != "running":
                return result
            time.sleep(0.02)
        self.fail("Detached fixture runner did not finish")

    def worker(self):
        task = engine.add_task(self.store, self.project["id"], "Write result.txt", "implementation")
        chat = engine.dispatch(self.store, task)
        run = self.store.one("SELECT id FROM runs WHERE chat=?", (chat,))["id"]
        self.assertEqual(self.wait(run)["status"], "finished")
        return task, chat

    def test_triage_scope_cannot_create_replacement_tasks(self):
        task, worker = self.worker()
        run = engine.start(self.store, self.lead['id'], 'Recover the existing task', 'autoplan', triage_task=task)
        self.assertEqual(self.wait(run)['status'], 'failed')
        self.assertEqual(len(self.store.rows('SELECT * FROM tasks')), 1)
        self.assertEqual(self.store.rows('SELECT * FROM features'), [])
        self.assertIn('triage must operate', self.store.one("SELECT text FROM messages WHERE chat=? AND role='error' ORDER BY id DESC LIMIT 1", (self.lead['id'],))['text'].lower())

    def test_queued_images_survive_move_and_reopen_then_resume_only_the_recipient(self):
        import base64
        from agent_orchestrator import lead_chat
        folder = self.root / 'recipient'
        folder.mkdir()
        project = engine.project(self.store, folder)
        chat = self.store.one('SELECT id FROM chats WHERE project=?', (project['id'],))['id']
        images = [self.root / 'one image.png', self.root / 'two.gif']
        data = [base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg=='),
                base64.b64decode('R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==')]
        for path, content in zip(images, data):
            path.write_bytes(content)
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES(?,?,?,?,?,?)",
                         ('busy', chat, 'older record', 'chat', 'running', time.time()))
        self.assertIn('saved', commands.execute(self.store, chat, '/plan First prompt', images))
        queued = self.store.one('SELECT * FROM lead_queue')
        self.assertEqual(queued['chat'], chat)
        for image in images:
            image.rename(image.with_suffix('.moved'))
        self.store.close()
        self.store = Store()
        self.assertEqual(self.store.one("SELECT attachments FROM runs WHERE id='busy'")['attachments'], '[]')
        self.store.write("UPDATE runs SET status='finished' WHERE id='busy'")
        self.assertEqual(lead_chat.pump(self.store), {})
        failed = self.store.one('SELECT * FROM lead_queue')
        self.assertIn('repository with a commit', failed['failure'])
        for key in ('id', 'chat', 'prompt', 'kind', 'attachments'):
            self.assertEqual(failed[key], queued[key])
        retry = f"/retry {failed['id']}"
        self.assertIn(retry, self.store.one('SELECT question FROM inbox WHERE chat=?', (chat,))['question'])
        with self.assertRaisesRegex(ValueError, 'in this chat'):
            commands.execute(self.store, self.lead['id'], retry)
        subprocess.run(['git', 'init', str(folder)], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(folder), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                        'commit', '--allow-empty', '-m', 'Initial'], check=True, capture_output=True)
        with patch.object(engine, 'has_commit', return_value=True), patch.object(subprocess, 'Popen', side_effect=OSError('spawn failed')):
            with self.assertRaisesRegex(OSError, 'spawn failed'):
                commands.execute(self.store, chat, retry)
        restored = self.store.one('SELECT * FROM lead_queue')
        self.assertEqual(restored['id'], queued['id'])
        self.assertEqual(restored['attachments'], queued['attachments'])
        self.assertEqual(restored['failure'], 'spawn failed')
        self.assertEqual(self.store.one("SELECT attachments FROM runs WHERE status='failed'")['attachments'], queued['attachments'])
        # Give the detached runner Git but no Codex executable on PATH.
        import shutil
        isolated_bin = self.root / 'no-codex'
        isolated_bin.mkdir()
        (isolated_bin / 'git').symlink_to(shutil.which('git'))
        with patch.dict(os.environ, {'PATH': str(isolated_bin)}):
            missing_codex_run = commands.execute(self.store, chat, retry).split()[-1]
            self.assertEqual(self.wait(missing_codex_run)['status'], 'failed')
        restored = self.store.one('SELECT * FROM lead_queue')
        self.assertIn('codex', restored['failure'])
        self.assertEqual(restored['id'], queued['id'])
        self.assertEqual(restored['attachments'], queued['attachments'])
        self.assertEqual(self.store.one('SELECT retry_queue FROM inbox WHERE closed IS NULL')['retry_queue'], queued['id'])
        run = commands.execute(self.store, chat, retry).split()[-1]
        self.assertEqual(self.wait(run)['attachments'], queued['attachments'])
        trace = json.loads((self.root / 'trace.json').read_text())
        self.assertEqual(Path(trace['cwd']).resolve(), folder.resolve())
        self.assertNotIn('resume', trace['argv'])
        self.assertEqual(trace['images'], [content.hex() for content in data])
        self.assertTrue(trace['prompt'].endswith('Human request:\nFirst prompt'))
        self.assertIn('Image: two.gif', next(m['text'] for m in self.store.transcript(chat) if m['role'] == 'you'))
        images[1].write_bytes(data[1])
        decision = self.store.question(chat, 'Which screenshot?', category='decision')
        with patch.object(engine, 'has_commit', return_value=False):
            with self.assertRaisesRegex(ValueError, 'repository with a commit'):
                commands.execute(self.store, chat, f'/answer {decision}', images[1:])
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (decision,))['closed'])
        failed_reply = self.store.one('SELECT * FROM lead_queue WHERE decision_id=?', (decision,))
        images[1].unlink()
        result = commands.execute(self.store, chat, f"/retry {failed_reply['id']}")
        self.assertEqual(self.wait(result.split()[-1])['status'], 'finished')
        trace = json.loads((self.root / 'trace.json').read_text())
        self.assertEqual(trace['argv'][trace['argv'].index('resume') + 1], 'thread-stub')
        self.assertEqual(trace['images'], [data[1].hex()])
        self.assertIn('Human request:\nUser response to decision: Which screenshot?', trace['prompt'])
        self.assertIsNotNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (decision,))['closed'])
        self.assertEqual(self.store.rows('SELECT id FROM runs WHERE chat!=?', (chat,)), [])
        self.assertFalse(any('two.gif' in m['text'] for m in self.store.transcript(self.lead['id'])))

    def test_detached_runner_finishes_decision_handoff_without_the_submitting_console(self):
        chat = self.lead['id']
        decision = self.store.question(chat, 'Which design?', category='decision')
        queued = self.store.write("""INSERT INTO lead_queue(chat,prompt,kind,decision_id,decision_answer)
                                  VALUES(?, 'Use the second design', 'chat', ?, 'Second')""", (chat, decision))
        # Start directly to bypass the console's post-launch decision update.
        with patch.dict(os.environ, {'STUB_MODE': 'incomplete'}):
            run = engine.start(self.store, chat, 'Use the second design', queued_id=queued)
            self.assertEqual(self.wait(run)['status'], 'failed')
        self.assertTrue(json.loads((self.root / 'trace.json').read_text())['prompt'].endswith('Use the second design'))
        item = self.store.one('SELECT * FROM inbox WHERE id=?', (decision,))
        self.assertEqual(item['answer'], 'Second')
        self.assertEqual(item['answer_queue'], queued)
        self.assertIsNotNone(item['closed'])
        self.assertEqual(self.store.rows('SELECT id FROM lead_queue'), [])
        self.assertEqual(self.store.rows('SELECT id FROM inbox WHERE retry_queue=?', (queued,)), [])

    def test_busy_worker_releases_unowned_images(self):
        import base64
        _, worker = self.worker()
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES(?,?,?,?,?,?)",
                         ('busy', worker, 'Other turn', 'chat', 'running', time.time()))
        try:
            image = self.root / 'busy.gif'
            image.write_bytes(base64.b64decode('R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=='))
            with self.assertRaisesRegex(ValueError, 'already has a running turn'):
                commands.execute(self.store, worker, 'Inspect', [image])
            self.assertEqual(list((self.store.root / 'attachments').iterdir()), [])
        finally:
            self.store.write("UPDATE runs SET status='finished' WHERE id='busy'")

    def test_workspace_without_skills_and_transition_to_repository(self):
        os.environ["AGENT_ORCHESTRATOR_SKILLS_ROOT"] = str(self.root / "empty collection")
        folder = self.root / "ordinary folder"
        folder.mkdir()
        project = engine.project(self.store, folder)
        lead = self.store.one("SELECT * FROM chats WHERE project=?", (project["id"],))
        for initialized in (False, True):
            if initialized:
                subprocess.run(["git", "init", str(folder)], check=True, capture_output=True)
            result = commands.execute(self.store, lead["id"], "Create a project")
            self.assertEqual(self.wait(result.split()[-1])["status"], "finished")
            trace = json.loads((self.root / "trace.json").read_text())
            self.assertIn('--skip-git-repo-check', trace['argv'])
            self.assertIn('sandbox_mode="read-only"', trace['argv'])
            self.assertIn('model_reasoning_effort="high"', trace['argv'])
            self.assertIn('Never write or edit code', trace['prompt'])
            self.assertFalse((folder / 'result.txt').exists())
            self.assertEqual(self.store.tasks(project['id']), [])
            self.assertEqual(engine.project(self.store, folder)['id'], project['id'])
        with self.assertRaisesRegex(ValueError, 'Feature planning requires'):
            engine.start(self.store, lead['id'], 'Plan features', 'plan')
        subprocess.run(['git', '-C', str(folder), '-c', 'user.name=Test', '-c',
                        'user.email=test@example.invalid', 'commit', '--allow-empty',
                        '-m', 'Initial'], check=True, capture_output=True)
        self.assertTrue(engine.has_commit(folder))
        self.assertEqual(engine.project(self.store, folder)['id'], project['id'])
        # The lead can reserve a turn before discovery skills are installed.
        with patch('agent_orchestrator.engine.subprocess.Popen') as popen, patch.object(engine, 'has_commit', return_value=True):
            popen.return_value.pid = 999999
            run = engine.start(self.store, lead['id'], 'Build features', 'autoplan')
        self.store.write("UPDATE runs SET status='finished' WHERE id=?", (run,))

    def test_detached_plan_worker_check_review_and_invalidation(self):
        run = engine.start(self.store, self.lead["id"], "Implement one result", "plan")
        self.assertEqual(self.wait(run)["status"], "finished")
        task = self.store.tasks()[0]
        self.assertEqual(task["skill"], "implementation")
        chat = engine.dispatch(self.store, task["id"])
        self.wait(self.store.one("SELECT id FROM runs WHERE chat=?", (chat,))["id"])
        tree = Path(self.store.chat(chat)["cwd"])
        self.assertTrue((tree / "result.txt").is_file())
        self.assertFalse((self.repo / "result.txt").exists())
        self.assertEqual(self.store.task(task["id"])["status"], "needs_review")
        self.assertFalse(engine.certify(self.store, task["id"]))
        self.assertEqual(engine.verify(self.store, task["id"], [sys.executable, "-c", "assert open('result.txt').read() == 'implemented\\n'"]), 0)
        self.assertEqual(self.store.task(task["id"])["status"], "needs_review")
        review = engine.review(self.store, task["id"], "verification-before-completion")
        self.assertEqual(self.wait(review)["status"], "finished")
        self.assertEqual(self.store.task(task["id"])["status"], "verified")
        (tree / "result.txt").write_text("changed after review\n")
        self.assertFalse(engine.certify(self.store, task["id"]))
        self.assertEqual(self.store.task(task["id"])["status"], "needs_review")

    def test_skill_is_required_before_dispatch(self):
        with self.assertRaisesRegex(ValueError, "not installed"):
            engine.add_task(self.store, self.project["id"], "Do work", "imaginary")
        self.assertEqual(self.store.tasks(), [])
        task = engine.add_task(self.store, self.project["id"], "Do work", "implementation")
        (self.collection / ".agents/skills/implementation/SKILL.md").unlink()
        with self.assertRaisesRegex(ValueError, "not installed"):
            engine.dispatch(self.store, task)
        self.assertFalse((self.store.root / "worktrees" / task).exists())

    def test_definition_of_done_reaches_worker_and_independent_reviewer(self):
        done = 'result.txt contains implemented and the acceptance check passes'
        engine.import_plan(self.store, self.lead, dumps({'tasks': [{'title': 'Result', 'prompt': 'Write result.txt', 'skill': 'implementation', 'definition_of_done': done}]}))
        task = self.store.tasks()[0]
        worker = engine.dispatch(self.store, task['id'])
        run = self.store.one('SELECT id FROM runs WHERE chat=?', (worker,))['id']
        self.assertEqual(self.wait(run)['status'], 'finished')
        self.assertIn(done, json.loads((self.root / 'trace.json').read_text())['prompt'])
        review = engine.review(self.store, task['id'], 'verification-before-completion')
        self.assertEqual(self.wait(review)['status'], 'finished')
        self.assertIn(done, json.loads((self.root / 'trace.json').read_text())['prompt'])
        with self.assertRaisesRegex(ValueError, 'Definition of done'):
            engine.import_plan(self.store, self.lead, dumps({'tasks': [{'title': 'Invalid', 'prompt': 'Work', 'skill': 'implementation', 'definition_of_done': ['not text']}]}))
        self.assertEqual(len(self.store.tasks()), 1)

    def test_invalid_plan_is_atomic(self):
        text = dumps({"tasks": [{"title":"good","prompt":"x","skill":"implementation"},
                                {"title":"bad","prompt":"y","skill":"missing"}]})
        with self.assertRaises(ValueError):
            engine.import_plan(self.store, self.lead, text)
        self.assertEqual(self.store.tasks(), [])

    def test_one_lead_per_canonical_project(self):
        subdir = self.repo / "src"
        subdir.mkdir()
        same = engine.project(self.store, subdir)
        self.assertEqual(self.project, same)
        self.assertEqual(len(self.store.chats()), 1)

    def test_success_prose_and_exit_zero_without_turn_completed_fail(self):
        os.environ["STUB_MODE"] = "incomplete"
        run = engine.start(self.store, self.lead["id"], "hello")
        self.assertEqual(self.wait(run)["status"], "failed")
        self.assertTrue(self.store.snapshot()["inbox"])

    def test_resume_uses_saved_thread_and_assigned_skill(self):
        task, chat = self.worker()
        (self.store.root / "models.json").write_text('{"worker":{"model":"fixture-model"}}')
        (self.store.root / "rates.json").write_text('{"models":{"fixture-model":{"input":2,"cached_input":1,"output":10}}}')
        run = engine.start(self.store, chat, "Continue")
        self.assertEqual(self.wait(run)["status"], "finished")
        self.assertAlmostEqual(self.store.one("SELECT cost FROM runs WHERE id=?", (run,))["cost"], 0.00028)
        trace = json.loads((self.root / "trace.json").read_text())
        self.assertIn("resume", trace["argv"])
        self.assertIn("thread-stub", trace["argv"])
        self.assertIn('sandbox_mode="workspace-write"', trace["argv"])
        self.assertIn('model="fixture-model"', trace["argv"])
        self.assertIn('model_reasoning_effort="medium"', trace["argv"])
        self.assertIn("Follow implementation instructions", trace["prompt"])
        self.assertEqual(Path(trace["cwd"]).resolve(), Path(self.store.chat(chat)["cwd"]).resolve())

    def test_invalid_model_settings_fail_before_provider_launch(self):
        (self.store.root / "models.json").write_text('{"lead":{"model":null}}')
        run = engine.start(self.store, self.lead["id"], "Inspect the project")
        self.assertEqual(self.wait(run)["status"], "failed")
        self.assertFalse((self.root / "trace.json").exists())
        self.assertTrue(any("models.json" in item["question"] for item in self.store.snapshot()["inbox"]))

    def test_readonly_review_and_original_base_are_explicit(self):
        task, chat = self.worker()
        run = engine.review(self.store, task, "verification-before-completion")
        self.wait(run)
        trace = json.loads((self.root / "trace.json").read_text())
        self.assertIn('sandbox_mode="read-only"', trace["argv"])
        self.assertIn('model_reasoning_effort="medium"', trace["argv"])
        self.assertIn(self.store.task(task)["base"], trace["prompt"])

    def test_failed_check_cannot_verify(self):
        task, chat = self.worker()
        self.assertEqual(engine.verify(self.store, task, [sys.executable, "-c", "raise SystemExit(2)"]), 2)
        self.wait(engine.review(self.store, task, "verification-before-completion"))
        self.assertNotEqual(self.store.task(task)["status"], "verified")

    def test_mutating_check_is_not_evidence(self):
        task, chat = self.worker()
        rc = engine.verify(self.store, task, [sys.executable, "-c", "open('result.txt','w').write('changed')"])
        self.assertEqual(rc, 125)

    def test_review_inbox_cannot_be_answered_to_certify(self):
        task, chat = self.worker()
        item = self.store.one("SELECT * FROM inbox WHERE chat=?", (chat,))
        with self.assertRaisesRegex(ValueError, "cannot certify"):
            commands.execute(self.store, chat, f"/answer {item['id']} looks fine")

    def test_unknown_cost_and_configured_cost(self):
        self.assertIsNone(engine.estimate_cost(self.store, [100, 20, 10]))
        (self.store.root / "rates.json").write_text('{"input":2,"cached_input":1,"output":10}')
        self.assertAlmostEqual(engine.estimate_cost(self.store, [100, 20, 10]), 0.00028)
        self.assertIsNone(engine.estimate_cost(self.store, [100, 20, 10], "configured-model"))
        (self.store.root / "rates.json").write_text(json.dumps({
            "models": {"configured-model": {"input": 2, "cached_input": 1, "output": 10}}
        }))
        self.assertAlmostEqual(engine.estimate_cost(self.store, [100, 20, 10], "configured-model"), 0.00028)
        self.assertIsNone(engine.estimate_cost(self.store, [100, 20, 10], "unknown-model"))
        self.assertIsNone(engine.estimate_cost(self.store, [100, 20, 10]))
        (self.store.root / "rates.json").write_text('{"input":"NaN","cached_input":1,"output":10}')
        self.assertIsNone(engine.estimate_cost(self.store, [100, 20, 10]))

    def test_duplicate_active_run_is_rejected(self):
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES(?,?,?,?,?,?)",
                         ("r-existing", self.lead["id"], "x", "chat", "running", time.time()))
        with self.assertRaisesRegex(ValueError, "already has"):
            engine.start(self.store, self.lead["id"], "hello")
        self.store.write("UPDATE runs SET status='finished' WHERE id='r-existing'")

    def test_explicit_skill_commands_install_in_shared_collection(self):
        def fake_add(argv, destination):
            self.assertEqual(destination, self.collection.resolve())
            self.assertEqual(argv[:4], ["npx", "--yes", "skills", "add"])
            name = argv[argv.index("--skill") + 1]
            entry = destination / ".agents/skills" / name / "SKILL.md"
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.write_text(name)
            return name

        skills.resolve("find-skills").unlink()
        with patch.object(skills, "run", side_effect=fake_add) as run:
            commands.execute(self.store, self.lead["id"], "/bootstrap")
            self.assertEqual(run.call_args.args[0][4], "https://github.com/vercel-labs/skills")
            commands.execute(self.store, self.lead["id"], "/setup")
            commands.execute(self.store, self.lead["id"], "/install ./local-source specialist")
            self.assertEqual(run.call_args.args[0][4], str((self.repo / "local-source").resolve()))
        for name in ["find-skills", "specialist", *(name for _, name in skills.PRESETS.values())]:
            self.assertEqual(skills.resolve(name).read_text(), name)
        self.assertFalse((self.repo / ".agents").exists())

    def test_unicode_layout_and_escape_sanitizing(self):
        self.assertNotIn("\x1b", tui.clean("hi\x1b[31m"))
        for size in (1, 8, 40, 80):
            self.assertLessEqual(tui.width(tui.clip("工作台 é 🚀 terminal", size)), size)
            self.assertTrue(all(tui.width(line) <= size for line in tui.wrap("工作台 é terminal", size) if size >= 2))

    def test_autoplan_dispatches_without_manual_task_launch(self):
        run = engine.start(self.store, self.lead["id"], "Implement one task", "autoplan")
        self.assertEqual(self.wait(run)["status"], "finished")
        task = self.store.tasks()[0]
        worker = self.store.one("SELECT * FROM runs WHERE chat=?", (task["chat"],))
        self.assertEqual(self.wait(worker["id"])["status"], "finished")
        self.assertEqual(self.store.task(task["id"])["status"], "needs_review")

    def test_discovery_install_dispatch_and_automatic_qa(self):
        codex = self.root / 'bin/codex'
        script = STUB.replace('if "break the request into" in prompt:', '\n'.join([
            'if "break the request into" in prompt and "Discovery results:" not in prompt:',
            '    final = json.dumps({"summary":"Finding backend skills", "searches":["python backend"]})',
            'elif "break the request into" in prompt and "Installed specialist" not in prompt:',
            '    final = json.dumps({"summary":"Preparing specialist", "installs":[{"source":"https://github.com/example/skills", "skill":"specialist", "reason":"Fixture reviewed"}]})',
            'elif "break the request into" in prompt:',
        ])).replace('"skill":"implementation"', '"skill":"specialist"')
        codex.write_text(script)
        npx = self.root / 'bin/npx'
        npx.write_text("#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\nif 'find' in sys.argv:\n print('Candidate example/skills specialist')\nelse:\n p=Path('.agents/skills/specialist'); p.mkdir(parents=True); (p/'SKILL.md').write_text('Backend implementation guidance'); print('Installed specialist')\n")
        run = engine.start(self.store, self.lead['id'], 'Build backend', 'autoplan')
        self.assertEqual(self.wait(run)['status'], 'finished')
        task = self.store.tasks()[0]
        self.assertEqual(task['skill'], 'specialist')
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not self.store.rows('SELECT * FROM reviews WHERE task=?', (task['id'],)):
            time.sleep(0.02)
        self.assertEqual(self.store.one('SELECT verdict FROM reviews WHERE task=?', (task['id'],))['verdict'], 'pass')
        self.assertEqual(self.store.task(task['id'])['status'], 'needs_review')
        self.assertEqual(self.git('status', '--porcelain'), '')
        self.assertEqual(skills.resolve('specialist'), self.collection.resolve() / ".agents/skills/specialist/SKILL.md")
        self.assertEqual(self.store.one('SELECT input_tokens FROM runs WHERE id=?', (run,))['input_tokens'], 300)
        self.assertIn('features.multi_agent=false', json.loads((self.root / 'trace.json').read_text())['argv'])

    def test_skill_discovery_has_a_finite_round_budget(self):
        script = STUB.replace('final = json.dumps({"summary":"One independent task", "tasks":[{"title":"Implement result", "prompt":"Write result.txt", "skill":"implementation"}]})', 'final = json.dumps({"summary":"Searching", "searches":["backend"]})')
        (self.root / 'bin/codex').write_text(script)
        (self.root / 'bin/npx').write_text('#!/bin/sh\necho candidate\n')
        run = engine.start(self.store, self.lead['id'], 'Build app', 'autoplan')
        self.assertEqual(self.wait(run)['status'], 'failed')
        self.assertEqual(self.store.tasks(), [])
        self.assertEqual(self.store.one('SELECT input_tokens FROM runs WHERE id=?', (run,))['input_tokens'], 600)
        self.assertIn('round limit', self.store.one('SELECT question FROM inbox')['question'])

    def test_explanations_do_not_create_blockers(self):
        script = STUB.replace('final = json.dumps({"summary":"One independent task", "tasks":[{"title":"Implement result", "prompt":"Write result.txt", "skill":"implementation"}]})', 'final = json.dumps({"summary":"Repository explanation", "tasks":[]})')
        (self.root / 'bin/codex').write_text(script)
        run = engine.start(self.store, self.lead['id'], 'Explain repository', 'autoplan')
        self.assertEqual(self.wait(run)['status'], 'finished')
        self.assertEqual(self.store.tasks(), [])
        self.assertEqual(self.store.rows('SELECT * FROM inbox'), [])

    def test_malformed_review_skill_fails_without_stranding_run(self):
        script = STUB.replace('"skill":"implementation"}]}', '"skill":"implementation"}], "review_skill":42}')
        (self.root / 'bin/codex').write_text(script)
        run = engine.start(self.store, self.lead['id'], 'Build app', 'autoplan')
        self.assertEqual(self.wait(run)['status'], 'failed')
        self.assertEqual(self.store.tasks(), [])
        self.assertIn('review_skill', self.store.one('SELECT question FROM inbox')['question'])

    def test_skill_action_bounds(self):
        with self.assertRaisesRegex(ValueError, 'one to four'):
            engine.prepare_skills(self.repo, {'searches': ['x'] * 5})
        with self.assertRaisesRegex(ValueError, 'HTTPS GitHub'):
            skills.install_managed('file:///tmp/bad', 'specialist')

    def test_projects_share_one_catalog_and_prefer_collection_over_global(self):
        other = self.root / "another project"
        other.mkdir()
        second = engine.project(self.store, other)
        lead = self.store.one("SELECT id FROM chats WHERE project=?", (second["id"],))
        for location, name in [(self.repo / ".agents/skills", "project-only"),
                               (Path.home() / ".agents/skills", "global-only"),
                               (Path(os.environ["CODEX_HOME"]) / "skills", "specialist"),
                               (self.collection / ".codex/skills", "specialist")]:
            entry = location / name / "SKILL.md"
            entry.parent.mkdir(parents=True)
            entry.write_text(name)
        listing = json.loads(commands.execute(self.store, self.lead["id"], "/skills"))
        self.assertEqual(listing, json.loads(commands.execute(self.store, lead["id"], "/skills")))
        self.assertNotIn("project-only", listing)
        self.assertEqual(Path(listing["global-only"]), (Path.home() / ".agents/skills/global-only/SKILL.md").resolve())
        self.assertEqual(Path(listing["specialist"]), (self.collection / ".codex/skills/specialist/SKILL.md").resolve())

    def test_lead_answer_preserves_planning_mode(self):
        def reserve(store, chat, prompt, kind, queued_id=None):
            store.write('DELETE FROM lead_queue WHERE id=?', (queued_id,))
            return 'r-answer'
        for kind in ('plan', 'autoplan'):
            with patch('agent_orchestrator.engine.subprocess.Popen') as popen, patch.object(engine, 'has_commit', return_value=True):
                popen.return_value.pid = 999999
                run = engine.start(self.store, self.lead['id'], 'Build', kind)
            self.store.write("UPDATE runs SET status='finished' WHERE id=?", (run,))
            self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES(?,?,?,?,?,?)", ('r-old-mediation-' + kind, self.lead['id'], 'Earlier answer', 'mediate:q-done', 'finished', time.time()))
            decision = self.store.question(self.lead['id'], 'Choose scope')
            with patch.object(engine, 'start', side_effect=reserve) as start:
                commands.execute(self.store, self.lead['id'], f"/answer {decision} Small scope")
                self.assertEqual(start.call_args.args[-1], kind)

    def test_automatic_review_waits_for_finished_worker(self):
        task, chat = self.worker()
        self.store.write("INSERT INTO automatic_reviews(task,skill) VALUES(?,?)", (task, 'verification-before-completion'))
        self.store.write("UPDATE chats SET status='running' WHERE id=?", (chat,))
        with patch.object(engine, 'review') as review:
            engine.pump_reviews(self.store)
            review.assert_not_called()
        self.store.write("UPDATE chats SET status='finished' WHERE id=?", (chat,))
        with patch.object(engine, 'review', side_effect=ValueError('Wait for the worker before reviewing')):
            engine.pump_reviews(self.store)
        self.assertEqual(self.store.one('SELECT attempted FROM automatic_reviews WHERE task=?', (task,))['attempted'], 0)
        with patch.object(engine, 'review', return_value='review') as review:
            engine.pump_reviews(self.store)
            engine.pump_reviews(self.store)
            self.assertEqual(review.call_count, 1)

    def question_stub(self, user_decision=False, malformed=False):
        response = '{}' if malformed else '{"question":"Use paid transcription or a local model?"}' if user_decision else '{"answer":"Use the existing repository convention and preserve privacy."}'
        script = STUB.replace('if "break the request into" in prompt:', '\n'.join([
            'if "engineering lead handling a worker question" in prompt:',
            '    final = ' + repr(response),
            'elif "Write result.txt" in prompt and "Lead direction" not in prompt and "User decision" not in prompt:',
            '    final = json.dumps({"question":"Which transcription approach fits the product vision?"})',
            'elif "break the request into" in prompt:',
        ]))
        (self.root / 'bin/codex').write_text(script)

    def wait_question(self, status):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            rows = self.store.rows('SELECT * FROM lead_questions WHERE status=?', (status,))
            if rows:
                return rows[0]
            time.sleep(0.02)
        self.fail('Question was not routed')

    def test_lead_answers_worker_using_user_vision(self):
        self.question_stub()
        self.store.message(self.lead['id'], 'you', 'Build a privacy-first learning catalog.')
        task, worker = self.worker()
        item = self.wait_question('answered')
        runs = self.store.rows('SELECT * FROM runs WHERE chat=? ORDER BY started', (worker,))
        self.assertEqual(len(runs), 2)
        self.assertEqual(self.wait(runs[-1]['id'])['status'], 'finished')
        mediation = self.store.one("SELECT * FROM runs WHERE kind LIKE 'mediate:%'")
        self.assertIn('privacy-first learning catalog', mediation['prompt'])
        self.assertIn('Write result.txt', mediation['prompt'])
        self.assertEqual(self.store.rows('SELECT * FROM inbox WHERE chat=?', (self.lead['id'],)), [])
        self.assertEqual(self.store.task(task)['status'], 'needs_review')

    def test_real_decision_is_answered_in_main_chat(self):
        self.question_stub(user_decision=True)
        task, worker = self.worker()
        item = self.wait_question('awaiting_user')
        inbox = self.store.one('SELECT * FROM inbox WHERE id=?', (item['inbox_id'],))
        self.assertEqual(inbox['chat'], self.lead['id'])
        self.assertEqual(self.store.rows('SELECT * FROM inbox WHERE chat=?', (worker,)), [])
        self.assertEqual(commands.execute(self.store, self.lead['id'], f"/answer {item['inbox_id']} Use a local model."), 'Decision sent to the worker.')
        run = self.store.one('SELECT * FROM runs WHERE chat=? ORDER BY started DESC LIMIT 1', (worker,))
        self.assertIn('Use a local model.', run['prompt'])
        self.assertEqual(self.wait(run['id'])['status'], 'finished')
        self.assertIsNotNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (item['inbox_id'],))['closed'])

    def test_image_only_worker_decision_retries_original_recipient_after_missing_codex(self):
        import base64
        import shutil

        self.question_stub(user_decision=True)
        _, worker = self.worker()
        question = self.wait_question('awaiting_user')
        image = self.root / 'answer.gif'
        data = base64.b64decode('R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==')
        image.write_bytes(data)
        isolated = self.root / 'git-only'
        isolated.mkdir()
        (isolated / 'git').symlink_to(shutil.which('git'))
        with patch.dict(os.environ, {'PATH': str(isolated)}):
            commands.execute(self.store, self.lead['id'], f"/answer {question['inbox_id']}", [image])
            run = self.store.one('SELECT id FROM runs WHERE chat=? ORDER BY started DESC LIMIT 1', (worker,))
            self.assertEqual(self.wait(run['id'])['status'], 'failed')
        image.unlink()
        failed = self.store.one('SELECT * FROM lead_queue WHERE question_id=?', (question['id'],))
        self.assertEqual(failed['chat'], worker)
        self.assertIsNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (question['inbox_id'],))['closed'])
        notice = self.store.one('SELECT id,chat FROM inbox WHERE retry_queue=?', (failed['id'],))
        self.assertEqual(notice['chat'], self.lead['id'])
        with self.assertRaisesRegex(ValueError, 'original recipient'):
            commands.execute(self.store, self.lead['id'], f"/answer {notice['id']} retry")
        with self.assertRaisesRegex(ValueError, 'in this chat'):
            commands.execute(self.store, worker, f"/retry {failed['id']}")
        commands.execute(self.store, self.lead['id'], f"/retry {failed['id']}")
        answered = self.wait_question('answered')
        self.assertEqual(answered['id'], question['id'])
        self.assertEqual(self.wait(answered['response_run'])['chat'], worker)
        trace = json.loads((self.root / 'trace.json').read_text())
        self.assertEqual(trace['images'], [data.hex()])
        self.assertIn('User decision for:', trace['prompt'])

    def test_closed_codex_stdin_retains_the_submission_for_retry(self):
        import base64

        chat = self.lead['id']
        prompt = 'Check the attached image. ' * 48000
        image = self.root / 'screenshot.gif'
        data = base64.b64decode('R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==')
        image.write_bytes(data)
        codex = self.root / 'bin/codex'
        codex.write_text('#!/usr/bin/env python3\nimport os\nos.close(0)\n')
        run = commands.execute(self.store, chat, '/plan ' + prompt, [image]).split()[-1]
        self.assertEqual(self.wait(run)['status'], 'failed')
        image.unlink()
        failed = self.store.one('SELECT * FROM lead_queue')
        self.assertIn('pipe', failed['failure'].lower())
        codex.write_text(STUB)
        commands.execute(self.store, chat, f"/retry {failed['id']}")
        retried = self.store.one("SELECT id FROM runs WHERE chat=? AND id!=?", (chat, run))
        self.assertEqual(self.wait(retried['id'])['status'], 'finished')
        trace = json.loads((self.root / 'trace.json').read_text())
        self.assertEqual(trace['images'], [data.hex()])
        self.assertTrue(trace['prompt'].endswith(prompt))

    def test_question_recursion_budget_escalates_instead_of_looping(self):
        task, worker = self.worker()
        for i in range(engine.MAX_QUESTION_ROUNDS):
            self.store.write("INSERT INTO lead_questions(id,worker,lead,question,status,created) VALUES(?,?,?,?,?,?)", (f'q-old-{i}', worker, self.lead['id'], 'Earlier question', 'answered', time.time()))
        self.store.write("INSERT INTO lead_questions(id,worker,lead,question,created) VALUES(?,?,?,?,?)", ('q-new', worker, self.lead['id'], 'Still unclear', time.time()))
        with patch.object(engine, 'start') as start:
            engine.pump_questions(self.store)
            start.assert_not_called()
        self.assertEqual(self.store.one("SELECT status FROM lead_questions WHERE id='q-new'")['status'], 'awaiting_user')

    def test_malformed_mediation_becomes_main_chat_decision(self):
        self.question_stub(malformed=True)
        self.worker()
        item = self.wait_question('awaiting_user')
        self.assertIn('Lead could not resolve', self.store.one('SELECT question FROM inbox WHERE id=?', (item['inbox_id'],))['question'])

    def test_reviewer_question_resumes_review_with_evidence(self):
        task, worker = self.worker()
        script = STUB.replace('elif "independent reviewer" in prompt:', '\n'.join([
            'elif "engineering lead handling a worker question" in prompt:',
            '    final = json.dumps({"answer":"Review against the original acceptance criteria."})',
            'elif "independent reviewer" in prompt and "Lead direction" not in prompt:',
            '    final = json.dumps({"question":"Which acceptance criteria apply?"})',
            'elif "independent reviewer" in prompt:',
        ]))
        (self.root / 'bin/codex').write_text(script)
        first = engine.review(self.store, task, 'verification-before-completion')
        self.assertEqual(self.wait(first)['status'], 'finished')
        item = self.wait_question('answered')
        run = self.store.one('SELECT * FROM runs WHERE chat=? ORDER BY started DESC LIMIT 1', (item['worker'],))
        self.assertEqual(run['kind'], 'review:' + task)
        self.assertEqual(self.wait(run['id'])['status'], 'finished')
        self.assertEqual(self.store.one('SELECT verdict FROM reviews WHERE task=?', (task,))['verdict'], 'pass')
        self.assertEqual(self.store.task(task)['status'], 'needs_review')

    def test_numbered_decision_and_interrupted_mediation(self):
        task, worker = self.worker()
        self.store.write("INSERT INTO lead_questions(id,worker,lead,question,status,created) VALUES(?,?,?,?,?,?)", ('q-interrupted', worker, self.lead['id'], 'Need choice', 'routing', time.time()))
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,pid,started) VALUES(?,?,?,?,?,?,?)", ('r-interrupted', self.lead['id'], 'Question', 'mediate:q-interrupted', 'running', 999999, 0))
        with patch.object(engine.os, 'kill', side_effect=ProcessLookupError):
            self.assertEqual(engine.recover(self.store), 1)
        item = self.wait_question('awaiting_user')
        with self.assertRaisesRegex(ValueError, 'cannot be dismissed'):
            commands.execute(self.store, self.lead['id'], f"/dismiss {item['inbox_id']}")
        commands.execute(self.store, self.lead['id'], f"/answer {item['inbox_id']} Keep current scope")
        self.assertEqual(self.wait_question('answered')['id'], item['id'])

    def test_recover_question_claims_before_and_after_response_start(self):
        task, worker = self.worker()
        for status in ('routing', 'answering'):
            inbox_id = self.store.question(self.lead['id'], 'Choose scope') if status == 'answering' else None
            self.store.write("INSERT INTO lead_questions(id,worker,lead,question,status,inbox_id,created) VALUES(?,?,?,?,?,?,?)", ('q-' + status, worker, self.lead['id'], 'Choose scope', status, inbox_id, time.time()))
        engine.recover_questions(self.store)
        self.assertEqual([item['status'] for item in self.store.rows('SELECT * FROM lead_questions')], ['awaiting_user', 'awaiting_user'])
        item = self.store.one("SELECT * FROM lead_questions WHERE id='q-answering'")
        self.store.write("UPDATE lead_questions SET status='answering' WHERE id=?", (item['id'],))
        self.store.write("UPDATE inbox SET answer='Chosen scope' WHERE id=?", (item['inbox_id'],))
        with patch('agent_orchestrator.engine.subprocess.Popen') as popen:
            popen.return_value.pid = 999999
            run = engine.resume_question_agent(self.store, item, 'Chosen scope')
        self.assertEqual(self.store.one('SELECT response_run FROM lead_questions WHERE id=?', (item['id'],))['response_run'], run)
        self.store.write("UPDATE runs SET status='finished' WHERE id=?", (run,))
        engine.recover_questions(self.store)
        self.assertEqual(self.store.one('SELECT status FROM lead_questions WHERE id=?', (item['id'],))['status'], 'answered')
        self.assertIsNotNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (item['inbox_id'],))['closed'])

    def test_recovery_does_not_interrupt_live_question_handoffs(self):
        task, worker = self.worker()
        engine.queue_question(self.store, self.store.chat(worker), 'Choose approach')
        item = self.store.one('SELECT * FROM lead_questions')
        start = engine.start
        observed = []
        def checked_start(*args, **kwargs):
            engine.recover_questions(self.store)
            observed.append(self.store.one('SELECT status FROM lead_questions')['status'])
            return start(*args, **kwargs)
        with patch.object(engine, 'start', side_effect=checked_start), patch('agent_orchestrator.engine.subprocess.Popen') as popen, patch.object(engine, 'has_commit', return_value=True):
            popen.return_value.pid = 999999
            engine.pump_questions(self.store)
        self.assertEqual(observed, ['pending'])
        engine.recover_questions(self.store)
        self.assertEqual(self.store.one('SELECT status FROM lead_questions')['status'], 'routing')
        self.assertEqual(self.store.rows('SELECT * FROM inbox WHERE chat=?', (self.lead['id'],)), [])
        run = self.store.one("SELECT id FROM runs WHERE kind LIKE 'mediate:%'")['id']
        self.store.write("UPDATE runs SET status='failed' WHERE id=?", (run,))
        engine.recover_questions(self.store)
        resume = engine.resume_question_agent
        def checked_resume(*args, **kwargs):
            engine.recover_questions(self.store)
            self.assertEqual(self.store.one('SELECT status FROM lead_questions')['status'], 'awaiting_user')
            return resume(*args, **kwargs)
        with patch.object(engine, 'resume_question_agent', side_effect=checked_resume), patch('agent_orchestrator.engine.subprocess.Popen') as popen:
            popen.return_value.pid = 999999
            engine.answer_worker_decision(self.store, item['id'], 'Use the local approach')
        response = self.store.one('SELECT response_run,status FROM lead_questions')
        self.assertEqual(response['status'], 'answering')
        engine.recover_questions(self.store)
        self.assertEqual(self.store.one('SELECT status FROM lead_questions')['status'], 'answering')
        self.store.write("UPDATE runs SET status='finished' WHERE id=?", (response['response_run'],))

    def test_failed_lead_reply_can_be_retried_from_main_chat(self):
        task, worker = self.worker()
        self.store.write("INSERT INTO lead_questions(id,worker,lead,question,status,created) VALUES(?,?,?,?,?,?)", ('q-spawn', worker, self.lead['id'], 'Choose approach', 'routing', time.time()))
        item = self.store.one("SELECT * FROM lead_questions WHERE id='q-spawn'")
        with patch('agent_orchestrator.engine.subprocess.Popen', side_effect=OSError('fixture spawn failed')):
            with self.assertRaises(OSError):
                engine.resume_question_agent(self.store, item, 'Lead direction')
        recovered = self.store.one("SELECT * FROM lead_questions WHERE id='q-spawn'")
        self.assertEqual(recovered['status'], 'awaiting_user')
        self.assertIsNone(recovered['response_run'])
        self.assertEqual(self.store.chat(worker)['status'], 'failed')
        commands.execute(self.store, self.lead['id'], f"/answer {recovered['inbox_id']} Use the current approach")
        recovered = self.store.one("SELECT * FROM lead_questions WHERE id='q-spawn'")
        self.assertEqual(self.wait(recovered['response_run'])['status'], 'finished')
        self.assertEqual(self.wait_question('answered')['id'], recovered['id'])

    def test_stale_inbox_can_be_dismissed_without_bypassing_verification(self):
        number = self.store.question(self.lead['id'], 'Old missing-skill notice')
        commands.execute(self.store, self.lead['id'], f'/dismiss {number}')
        self.assertIsNotNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (number,))['closed'])
        number = self.store.question(self.lead['id'], 'Review required: check evidence')
        with self.assertRaisesRegex(ValueError, 'cannot be dismissed'):
            commands.execute(self.store, self.lead['id'], f'/dismiss {number}')

    def test_all_independent_tasks_dispatch_without_concurrency_cap(self):
        plan = {'tasks': [{'title': f'Independent task {i}', 'prompt': 'Implement', 'skill': 'implementation'} for i in range(13)]}
        self.assertEqual(engine.import_plan(self.store, self.lead, dumps(plan)), 13)
        with patch("agent_orchestrator.engine.start", return_value="r-fixture"):
            self.assertEqual(engine.enqueue(self.store, self.project["id"]), 13)
            self.assertEqual(engine.pump(self.store), 0)
        self.assertEqual(len({task['branch'] for task in self.store.tasks()}), 13)

    def test_stale_queue_snapshot_does_not_block_running_task(self):
        task_id = engine.add_task(self.store, self.project['id'], 'Work', 'implementation')
        self.store.write("UPDATE tasks SET status='queued' WHERE id=?", (task_id,))
        dispatch = engine.dispatch
        def concurrent_dispatch(store, queued_id):
            store.write("UPDATE tasks SET status='running' WHERE id=?", (queued_id,))
            return dispatch(store, queued_id)
        with patch.object(engine, 'dispatch', side_effect=concurrent_dispatch):
            self.assertEqual(engine.pump(self.store), 0)
        self.assertEqual(self.store.task(task_id)['status'], 'running')
        self.assertEqual(self.store.rows('SELECT * FROM inbox'), [])

    def test_planner_decision_remains_actionable_and_cannot_be_dismissed(self):
        engine.import_plan(self.store, self.lead, dumps({'tasks': [], 'question': 'Keep archived items?'}))
        item = self.store.one('SELECT * FROM inbox')
        self.assertEqual(item['category'], 'decision')
        with self.assertRaisesRegex(ValueError, 'cannot be dismissed'):
            commands.execute(self.store, self.lead['id'], f"/dismiss {item['id']}")
        result = commands.execute(self.store, self.lead['id'], f"/answer {item['id']} Keep them")
        run = self.wait(result.split()[-1])
        self.assertIn('Selected answer: Keep them', run['prompt'])
        self.assertIsNotNone(self.store.one('SELECT * FROM inbox')['closed'])

    def test_start_has_no_global_concurrency_cap(self):
        runs = []
        with patch('agent_orchestrator.engine.subprocess.Popen') as popen, patch.object(engine, 'has_commit', return_value=True):
            popen.return_value.pid = 999999
            for i in range(11):
                chat_id = f'agent-{i}'
                role = 'worker' if i < 8 else 'reviewer'
                self.store.write("INSERT INTO chats(id,project,name,role,skill,skill_path,cwd,created,updated) VALUES(?,?,?,?,?,?,?,?,?)", (chat_id, self.project['id'], 'Agent', role, 'implementation', '', str(self.repo), time.time(), time.time()))
                runs.append(engine.start(self.store, chat_id, 'Inspect', 'chat'))
        self.assertEqual(len(runs), 11)
        for run in runs:
            self.store.write("UPDATE runs SET status='finished' WHERE id=?", (run,))


if __name__ == "__main__":
    unittest.main()
