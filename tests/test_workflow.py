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
Path(os.environ["STUB_TRACE"]).write_text(json.dumps({"argv":sys.argv[1:],"cwd":os.getcwd(),"prompt":prompt}))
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
            self.store.question(self.lead['id'], 'Choose scope')
            item = self.store.one('SELECT id FROM inbox WHERE closed IS NULL')
            with patch.object(engine, 'start', side_effect=reserve) as start:
                commands.execute(self.store, self.lead['id'], f"/answer {item['id']} Small scope")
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

    def question_stub(self, user_decision=None, malformed=False):
        response = '{}' if malformed else json.dumps({"question": user_decision}) if user_decision else '{"answer":"Use the existing repository convention and preserve privacy."}'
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
        self.question_stub(user_decision='Use paid transcription or a local model?')
        task, worker = self.worker()
        item = self.wait_question('awaiting_user')
        inbox = self.store.one('SELECT * FROM inbox WHERE id=?', (item['inbox_id'],))
        self.assertEqual(inbox['chat'], self.lead['id'])
        self.assertEqual(self.store.rows('SELECT * FROM inbox WHERE chat=?', (worker,)), [])
        self.assertEqual(commands.execute(self.store, self.lead['id'], "Use a local model."), 'Answer submitted.')
        with self.assertRaisesRegex(ValueError, 'no longer open'):
            commands.execute(self.store, self.lead['id'], f"/answer {item['inbox_id']} Use a local model.")
        run = self.store.one('SELECT * FROM runs WHERE chat=? ORDER BY started DESC LIMIT 1', (worker,))
        self.assertIn('Use a local model.', run['prompt'])
        self.assertEqual(self.wait(run['id'])['status'], 'finished')
        self.assertIsNotNone(self.store.one('SELECT closed FROM inbox WHERE id=?', (item['inbox_id'],))['closed'])

    def test_branch_name_reaches_waiting_worker(self):
        self.question_stub(user_decision='Which branch should the worker target?')
        _, worker = self.worker()
        item = self.wait_question('awaiting_user')
        commands.execute(self.store, self.lead['id'], 'release/2.x')
        response = self.store.one('SELECT response_run FROM lead_questions WHERE id=?', (item['id'],))
        run = self.wait(response['response_run'])
        self.assertEqual(run['chat'], worker)
        self.assertIn('release/2.x', run['prompt'])
        self.assertEqual(run['status'], 'finished')

    def test_new_database_name_reaches_waiting_worker(self):
        self.question_stub(user_decision='Which database should the worker use?')
        _, worker = self.worker()
        item = self.wait_question('awaiting_user')
        commands.execute(self.store, self.lead['id'], 'Use PostgreSQL')
        response = self.store.one('SELECT response_run FROM lead_questions WHERE id=?', (item['id'],))
        run = self.wait(response['response_run'])
        self.assertEqual(run['chat'], worker)
        self.assertIn('Use PostgreSQL', run['prompt'])
        self.assertEqual(run['status'], 'finished')

    def test_command_reply_resumes_waiting_worker(self):
        self.question_stub(user_decision='What command should the worker run?')
        _, worker = self.worker()
        item = self.wait_question('awaiting_user')
        commands.execute(self.store, self.lead['id'], 'Run pytest -q')
        answer = self.store.one('SELECT response_run FROM lead_questions WHERE id=?', (item['id'],))
        run = self.wait(answer['response_run'])
        self.assertEqual(run['chat'], worker)
        self.assertIn('Run pytest -q', run['prompt'])
        self.assertEqual(run['status'], 'finished')
        self.assertEqual(self.store.one('SELECT answer FROM inbox WHERE id=?', (item['inbox_id'],))['answer'], 'Run pytest -q')

    def test_busy_activity_direction_resumes_once_after_reopen(self):
        task, worker = self.worker()
        self.store.write("UPDATE chats SET thread='worker-thread' WHERE id=?", (worker,))
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy',?,'old','chat','running',0)", (worker,))
        text = 'Apply only to the selected worker'
        result = commands.activity(self.store, self.project['id'], worker, None, 'direction', text)
        self.assertIn('saved', result)
        queued_id = self.store.one('SELECT id FROM lead_queue')['id']
        self.store.close()
        self.store = Store()
        other = self.root / 'other project'
        other.mkdir()
        project = engine.project(self.store, other)
        with self.assertRaises(ValueError):
            commands.activity(self.store, project['id'], worker, None, 'direction', text)
        self.store.write("UPDATE runs SET status='finished' WHERE id='busy'")
        engine.recover(self.store)
        engine.pump(self.store)
        runs = self.store.rows("SELECT * FROM runs WHERE prompt=?", (text,))
        self.assertEqual([r['chat'] for r in runs], [worker])
        self.assertEqual(self.wait(runs[0]['id'])['status'], 'finished')
        trace = json.loads((self.root / 'trace.json').read_text())
        self.assertIn('worker-thread', trace['argv'])
        self.assertIn('Follow implementation instructions.', trace['prompt'])
        self.assertEqual(self.store.rows("SELECT * FROM lead_queue"), [])
        self.assertEqual(self.store.rows('SELECT role FROM messages WHERE delivery_queue=? ORDER BY id', (queued_id,)),
                         [{'role': 'desk'}, {'role': 'you'}])

    def test_recover_direction_after_reserving_process_exits_before_runner_launch(self):
        _, worker = self.worker()
        direction = 'Recover this direction once'
        script = """
import os, sys
from unittest.mock import patch
from agent_orchestrator import lead_chat
from agent_orchestrator.store import Store
with patch('agent_orchestrator.engine.subprocess.Popen', side_effect=lambda *a, **kw: os._exit(73)):
    lead_chat.submit(Store(), sys.argv[1], sys.argv[2])
"""
        result = subprocess.run([sys.executable, '-c', script, worker, direction])
        self.assertEqual(result.returncode, 73)
        self.store.close()
        self.store = Store()
        reservation = self.store.one("SELECT reserved_run FROM lead_queue WHERE chat=?", (worker,))['reserved_run']
        self.assertTrue(reservation)
        engine.recover(self.store)
        engine.run(self.store, reservation)  # A late child of the interrupted reservation.
        engine.recover(self.store)
        runs = self.store.rows("SELECT id,status FROM runs WHERE chat=? AND prompt=? ORDER BY started", (worker, direction))
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0]['status'], 'interrupted')
        self.assertEqual(self.wait(runs[1]['id'])['status'], 'finished')
        self.assertEqual([m['text'] for m in self.store.transcript(worker) if m['role'] == 'you' and m['text'] == direction], [direction])
        self.assertEqual(self.store.rows("SELECT id FROM lead_queue WHERE chat=?", (worker,)), [])

    def test_runner_crash_before_provider_launch_or_during_handoff(self):
        _, worker = self.worker()
        script = """
import os, sys
from unittest.mock import Mock, patch
from agent_orchestrator import engine, lead_chat
from agent_orchestrator.store import Store
store = Store()
def launch(argv, **kwargs):
    if argv[0] == 'codex':
        if sys.argv[2] == 'before launch':
            os._exit(73)
        provider = Mock()
        provider.stdin.write.side_effect = lambda prompt: os._exit(74)
        return provider
    engine.run(store, argv[-1])
with patch('agent_orchestrator.engine.subprocess.Popen', side_effect=launch):
    lead_chat.submit(store, sys.argv[1], sys.argv[2])
"""
        for direction, code in [('before launch', 73), ('during handoff', 74)]:
            with self.subTest(direction=direction):
                result = subprocess.run([sys.executable, '-c', script, worker, direction])
                self.assertEqual(result.returncode, code)
                self.store.close()
                self.store = Store()
                engine.recover(self.store)
                runs = self.store.rows("SELECT id,status FROM runs WHERE chat=? AND prompt=? ORDER BY started", (worker, direction))
                self.assertEqual(runs[0]['status'], 'interrupted')
                if code == 73:
                    self.assertEqual(len(runs), 2)
                    self.assertEqual(self.wait(runs[1]['id'])['status'], 'finished')
                    self.assertEqual([m['text'] for m in self.store.transcript(worker)
                                      if m['role'] == 'you' and m['text'] == direction], [direction])
                else:
                    self.assertEqual(len(runs), 1)
                    notice = self.store.one("SELECT * FROM inbox WHERE chat=? AND category='delivery' AND closed IS NULL", (worker,))
                    self.assertEqual(json.loads(notice['options'])[0]['value'], direction)
                self.assertEqual(self.store.rows("SELECT id FROM lead_queue WHERE chat=?", (worker,)), [])

    def test_activity_reviewer_answer_resumes_original_read_only_review(self):
        task, worker = self.worker()
        script = STUB.replace('elif "independent reviewer" in prompt:', '\n'.join([
            'elif "engineering lead handling a worker question" in prompt:',
            '    final = json.dumps({"question":"Use the original criteria?"})',
            'elif "independent reviewer" in prompt and "User decision for:" not in prompt:',
            '    final = json.dumps({"question":"Which criteria?"})',
            'elif "independent reviewer" in prompt:',
        ]))
        (self.root / 'bin/codex').write_text(script)
        first = engine.review(self.store, task, 'verification-before-completion')
        reviewer = self.wait(first)['chat']
        question = self.wait_question('awaiting_user')
        number = question['inbox_id']

        def answer(chat):
            commands.activity(self.store, self.project['id'], chat, number, 'answer', 'Yes')
        with self.assertRaises(ValueError):
            answer(worker)
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('busy',?,'work','chat','running',0)", (worker,))
        answer(reviewer)
        queued = self.store.one("SELECT * FROM lead_queue WHERE question_id=?", (question['id'],))
        self.assertEqual((queued['chat'], queued['kind']), (reviewer, 'review:' + task))
        self.assertIsNone(queued['reserved_run'])
        self.store.close()
        self.store = Store()
        with self.assertRaises(ValueError):
            answer(reviewer)
        self.store.write("UPDATE runs SET status='finished' WHERE id='busy'")
        engine.recover(self.store)
        with self.assertRaises(ValueError):
            answer(reviewer)
        run = self.store.one("SELECT * FROM runs WHERE id=(SELECT response_run FROM lead_questions WHERE id=?)", (question['id'],))
        self.assertEqual((run['kind'], run['chat']), ('review:' + task, reviewer))
        self.assertEqual(self.wait(run['id'])['status'], 'finished')
        trace = json.loads((self.root / 'trace.json').read_text())
        self.assertIn('sandbox_mode="read-only"', trace['argv'])
        self.assertIn('Follow verification-before-completion instructions.', trace['prompt'])
        self.assertEqual(self.store.one("SELECT verdict FROM reviews WHERE task=? AND chat=?", (task, reviewer))['verdict'], 'pass')

    def test_activity_blocker_requires_pending_owned_item(self):
        task, worker = self.worker()
        number = self.store.one("SELECT id FROM inbox WHERE chat=? AND closed IS NULL", (worker,))['id']
        commands.execute(self.store, self.lead['id'], '/feature-check git status --short')
        def act(action):
            return commands.activity(self.store, self.project['id'], worker, number, action, '')
        with self.assertRaises(ValueError):
            act('dismiss')
        self.assertIn('passed', act('check'))
        self.assertEqual(self.store.task(task)['status'], 'needs_review')
        act('review')
        review = self.store.one("SELECT id FROM runs WHERE kind=?", ('review:' + task,))
        self.assertEqual(self.wait(review['id'])['status'], 'finished')
        self.assertEqual(self.store.task(task)['status'], 'verified')
        with self.assertRaises(ValueError):
            act('review')

    def test_activity_check_rechecks_running_turn_after_fingerprinting(self):
        task, worker = self.worker()
        item = self.store.one("SELECT id FROM inbox WHERE chat=? AND closed IS NULL", (worker,))['id']
        original = engine.fingerprint

        def resume_worker(cwd):
            result = original(cwd)
            other = Store(self.store.root)
            try:
                other.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES('resumed',?,'work','chat','running',0)", (worker,))
            finally:
                other.close()
            return result

        marker = self.root / 'unexpected'
        try:
            with patch.object(engine, 'fingerprint', side_effect=resume_worker), self.assertRaises(ValueError):
                engine.operator_verify(self.store, task, [sys.executable, '-c', f"open({str(marker)!r}, 'w').close()"], check_item=item)
            self.assertFalse(marker.exists())
            self.assertFalse(self.store.rows("SELECT id FROM checks WHERE task=?", (task,)))
        finally:
            self.store.write("UPDATE runs SET status='finished' WHERE id='resumed'")

    def test_activity_repairs_latest_failed_check_with_output(self):
        from agent_orchestrator.inbox import activity_actions, pending_item
        task, worker = self.worker()
        number = self.store.one("SELECT id FROM inbox WHERE chat=? AND closed IS NULL", (worker,))['id']
        def actions():
            return activity_actions(pending_item(self.store, self.project['id'], number))

        self.assertNotIn('repair', actions())
        fail = [sys.executable, '-c', "print('Keyboard focus assertion failed'); raise SystemExit(3)"]
        self.assertEqual(engine.operator_verify(self.store, task, fail, check_item=number), 3)
        self.assertIn('repair', actions())
        self.assertEqual(engine.verify(self.store, task, ['git', 'status', '--short']), 0)
        self.assertNotIn('repair', actions())
        engine.operator_verify(self.store, task, fail, check_item=number)
        commands.activity(self.store, self.project['id'], worker, number, 'repair', 'Keep focus visible')
        run = self.store.one("SELECT * FROM runs WHERE chat=? ORDER BY started DESC LIMIT 1", (worker,))
        self.assertIn('Keep focus visible', run['prompt'])
        self.assertIn('Failed check (exit 3)', run['prompt'])
        self.assertTrue(run['prompt'].endswith('Keyboard focus assertion failed\n'))
        self.assertEqual(self.wait(run['id'])['status'], 'finished')

    def test_activity_rechecks_verification_notice_before_launch(self):
        from agent_orchestrator import features, lead_actions
        marker = self.root / 'unexpected-check'
        features.configure_check(self.store, self.project['id'], [sys.executable, '-c',
                                 f"from pathlib import Path; Path({str(marker)!r}).touch()"])
        for action in ('check', 'review'):
            with self.subTest(action=action):
                task, worker = self.worker()
                self.wait(engine.review(self.store, task, 'verification-before-completion'))
                item = self.store.one("SELECT id FROM inbox WHERE chat=? AND closed IS NULL", (worker,))['id']
                execute = lead_actions.execute

                def certify_before_launch(*args, **kwargs):
                    other = Store(self.store.root)
                    try:
                        self.assertEqual(engine.verify(other, task, ['git', 'status', '--short']), 0)
                        self.assertEqual(other.task(task)['status'], 'verified')
                    finally:
                        other.close()
                    return execute(*args, **kwargs)

                with patch.object(lead_actions, 'execute', side_effect=certify_before_launch), self.assertRaises(ValueError):
                    commands.activity(self.store, self.project['id'], worker, item, action, '')
                self.assertFalse(marker.exists())
                self.assertEqual(len(self.store.rows("SELECT id FROM runs WHERE kind=?", ('review:' + task,))), 1)
                self.assertEqual(len(self.store.rows("SELECT id FROM checks WHERE task=?", (task,))), 1)

    def test_review_supersedes_automatic_review_notice(self):
        task, worker = self.worker()
        notice = self.store.question(worker, 'Automatic review could not start: fixture')
        def request():
            return commands.activity(self.store, self.project['id'], worker, notice, 'review', '')
        self.assertIn('review started', request())
        run = self.store.one("SELECT id FROM runs WHERE kind=?", ('review:' + task,))
        self.wait(run['id'])
        self.assertIsNotNone(self.store.one("SELECT closed FROM inbox WHERE id=?", (notice,))['closed'])
        # Older ledgers can still contain the open notice after a recorded review.
        self.store.write("UPDATE inbox SET closed=NULL WHERE id=?", (notice,))
        for _ in range(2):
            with self.assertRaises(ValueError):
                request()
            engine.verify(self.store, task, ['git', 'status', '--short'])
        self.assertEqual(self.store.task(task)['status'], 'verified')
        self.assertEqual(len(self.store.rows("SELECT id FROM runs WHERE kind=?", ('review:' + task,))), 1)

    def test_review_supersedes_an_earlier_reviewers_failure(self):
        task, worker = self.worker()
        reviewer = self.wait(engine.review(self.store, task, 'verification-before-completion'))['chat']
        notice = self.store.question(reviewer, 'Run failed: invalid verdict')
        def request():
            return commands.activity(self.store, self.project['id'], reviewer, notice, 'review', '')
        engine.verify(self.store, task, ['git', 'status', '--short'])
        # The worker can still need review if the verified revision changes.
        (Path(self.store.chat(worker)['cwd']) / 'result.txt').write_text('updated')
        engine.certify(self.store, task)
        self.assertIn('review started', request())
        run = self.store.one("SELECT id FROM runs WHERE kind=? ORDER BY started DESC LIMIT 1", ('review:' + task,))
        self.assertEqual(self.wait(run['id'])['status'], 'finished')
        self.assertIsNotNone(self.store.one("SELECT closed FROM inbox WHERE id=?", (notice,))['closed'])
        self.store.write("UPDATE inbox SET closed=NULL WHERE id=?", (notice,))
        with self.assertRaises(ValueError):
            request()
        engine.verify(self.store, task, ['git', 'status', '--short'])
        self.assertEqual(self.store.task(task)['status'], 'verified')
        with self.assertRaises(ValueError):
            request()

    def test_activity_repair_consumes_current_notice_and_rejects_stale_findings(self):
        task, worker = self.worker()
        stub = self.root / 'bin/codex'
        stub.write_text(STUB.replace('"verdict":"pass","findings":[]', '"verdict":"fail","findings":["Fix focus order"]'))
        reviewer = self.wait(engine.review(self.store, task, 'verification-before-completion'))['chat']
        stub.write_text(STUB)

        def notice():
            return self.store.question(reviewer, 'QA found issues: fix the focus order')
        def repair(number):
            return commands.activity(self.store, self.project['id'], reviewer, number, 'repair', '')
        current = self.store.one("SELECT id FROM inbox WHERE chat=? AND question LIKE 'QA found issues:%'", (reviewer,))['id']
        stale = notice()
        with patch.object(engine.subprocess, 'Popen', side_effect=OSError('runner unavailable')):
            with self.assertRaises(OSError):
                repair(current)
        self.assertIsNone(self.store.one("SELECT closed FROM inbox WHERE id=?", (current,))['closed'])
        repair(current)
        self.assertIsNotNone(self.store.one("SELECT closed FROM inbox WHERE id=?", (current,))['closed'])
        job = self.store.one("SELECT id FROM runs WHERE chat=? ORDER BY started DESC LIMIT 1", (worker,))
        self.assertEqual(self.wait(job['id'])['status'], 'finished')
        from agent_orchestrator.inbox import activity_actions, pending_item
        self.assertEqual(self.store.task(task)['status'], 'needs_review')
        self.assertEqual(activity_actions(pending_item(self.store, self.project['id'], stale)), ['dismiss'])
        for number in (current, stale):
            with self.assertRaises(ValueError):
                repair(number)
        engine.verify(self.store, task, ['git', 'status', '--short'])
        self.wait(engine.review(self.store, task, 'verification-before-completion'))
        self.assertEqual(self.store.task(task)['status'], 'verified')
        verified_notice = notice()
        with self.assertRaises(ValueError):
            repair(verified_notice)

    def test_failed_provider_launch_retries_direction_on_original_reviewer(self):
        import shutil
        from agent_orchestrator.inbox import choices
        task, worker = self.worker()
        reviewer = self.wait(engine.review(self.store, task, 'verification-before-completion'))['chat']
        self.store.write("UPDATE chats SET thread='original-review' WHERE id=?", (reviewer,))
        isolated = self.root / 'only-git'
        isolated.mkdir()
        (isolated / 'git').symlink_to(shutil.which('git'))
        direction = 'Review the keyboard path again'
        def send(action, number, text):
            result = commands.activity(self.store, self.project['id'], reviewer, number, action, text)
            return self.wait(result.split()[-1])
        with patch.dict(os.environ, {'PATH': str(isolated)}):
            self.assertEqual(send('direction', None, direction)['status'], 'failed')
        failure = self.store.one("SELECT id FROM inbox WHERE chat=? AND category='delivery' AND closed IS NULL", (reviewer,))
        stub = self.root / 'bin/codex'
        stub.write_text("#!/usr/bin/env python3\nimport sys\nsys.stdin.read()\nprint('{\"type\":\"error\",\"message\":\"Authorization failed\"}')\nsys.exit(1)\n")
        self.assertEqual(send('retry', failure['id'], direction)['status'], 'failed')
        stub.write_text(STUB)
        notice = self.store.one("SELECT * FROM inbox WHERE chat=? AND category='delivery' AND closed IS NULL", (reviewer,))
        original = choices(notice)[0]['value']
        self.assertEqual(original, direction)
        run = send('retry', notice['id'], original)
        self.assertEqual((run['chat'], run['kind'], run['status']), (reviewer, 'review:' + task, 'finished'))
        trace = json.loads((self.root / 'trace.json').read_text())
        self.assertIn('original-review', trace['argv'])
        self.assertIn('sandbox_mode="read-only"', trace['argv'])
        self.assertTrue(trace['prompt'].endswith(direction))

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
        self.assertEqual(self.store.one('SELECT status FROM lead_questions WHERE id=?', (item['id'],))['status'], 'answered')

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
        def check_queued(*args, **kwargs):
            engine.recover_questions(self.store)
            self.assertEqual(self.store.one('SELECT status FROM lead_questions')['status'], 'queued')
            return start(*args, **kwargs)
        with patch.object(engine, 'start', side_effect=check_queued), patch('agent_orchestrator.engine.subprocess.Popen') as popen:
            popen.return_value.pid = 999999
            engine.answer_worker_decision(self.store, item['id'], 'Use the local approach')
        response = self.store.one('SELECT response_run,status FROM lead_questions')
        self.assertEqual(response['status'], 'answered')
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
        self.assertEqual(recovered['status'], 'answered')
        self.assertEqual(self.wait(recovered['response_run'])['status'], 'finished')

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
        with patch.object(engine, 'start', return_value='r-answer') as start:
            commands.execute(self.store, self.lead['id'], f"/answer {item['id']} Keep them")
            self.assertIn('Selected answer: Keep them', start.call_args.args[2])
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
