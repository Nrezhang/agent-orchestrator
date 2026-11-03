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
        for name in ("find-skills", "implementation", "verification-before-completion"):
            path = self.repo / ".agents/skills" / name
            path.mkdir(parents=True)
            (path / "SKILL.md").write_text(f"---\nname: {name}\n---\nFollow {name} instructions.\n")
        bindir = self.root / "bin"
        bindir.mkdir()
        (bindir / "codex").write_text(STUB)
        (bindir / "codex").chmod(0o755)
        self.env = patch.dict(os.environ, {"AGENT_ORCHESTRATOR_HOME": str(self.root / "state"),
            "CODEX_HOME": str(self.root / "codex-home"), "HOME": str(self.root / "home"),
            "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
            "STUB_TRACE": str(self.root / "trace.json"), "STUB_MODE": "normal"})
        self.env.start()
        self.store = Store()
        self.project = engine.project(self.store, self.repo)
        self.lead = self.store.one("SELECT * FROM chats WHERE role='lead'")

    def tearDown(self):
        running = self.store.rows("SELECT * FROM runs WHERE status='running'")
        for job in running:
            self.wait(job["id"])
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
        (self.repo / ".agents/skills/implementation/SKILL.md").unlink()
        with self.assertRaisesRegex(ValueError, "not installed"):
            engine.dispatch(self.store, task)
        self.assertFalse((self.store.root / "worktrees" / task).exists())

    def test_invalid_plan_is_atomic(self):
        text = dumps({"tasks": [{"title":"good","prompt":"x","skill":"implementation"},
                                {"title":"bad","prompt":"y","skill":"missing"}]})
        with self.assertRaises(ValueError):
            engine.import_plan(self.store, self.lead, text)
        self.assertEqual(self.store.tasks(), [])

    def test_one_lead_per_canonical_project(self):
        same = engine.project(self.store, self.repo / ".agents")
        self.assertEqual(self.project, same)
        self.assertEqual(len(self.store.chats()), 1)

    def test_success_prose_and_exit_zero_without_turn_completed_fail(self):
        os.environ["STUB_MODE"] = "incomplete"
        run = engine.start(self.store, self.lead["id"], "hello")
        self.assertEqual(self.wait(run)["status"], "failed")
        self.assertTrue(self.store.snapshot()["inbox"])

    def test_resume_uses_saved_thread_and_assigned_skill(self):
        task, chat = self.worker()
        run = engine.start(self.store, chat, "Continue")
        self.assertEqual(self.wait(run)["status"], "finished")
        trace = json.loads((self.root / "trace.json").read_text())
        self.assertIn("resume", trace["argv"])
        self.assertIn("thread-stub", trace["argv"])
        self.assertIn('sandbox_mode="workspace-write"', trace["argv"])
        self.assertIn("Follow implementation instructions", trace["prompt"])
        self.assertEqual(Path(trace["cwd"]).resolve(), Path(self.store.chat(chat)["cwd"]).resolve())

    def test_readonly_review_and_original_base_are_explicit(self):
        task, chat = self.worker()
        run = engine.review(self.store, task, "verification-before-completion")
        self.wait(run)
        trace = json.loads((self.root / "trace.json").read_text())
        self.assertIn('sandbox_mode="read-only"', trace["argv"])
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
        (self.store.root / "rates.json").write_text('{"input":"NaN","cached_input":1,"output":10}')
        self.assertIsNone(engine.estimate_cost(self.store, [100, 20, 10]))

    def test_duplicate_active_run_is_rejected(self):
        self.store.write("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES(?,?,?,?,?,?)",
                         ("r-existing", self.lead["id"], "x", "chat", "running", time.time()))
        with self.assertRaisesRegex(ValueError, "already has"):
            engine.start(self.store, self.lead["id"], "hello")
        self.store.write("UPDATE runs SET status='finished' WHERE id='r-existing'")

    def test_requested_skills_bootstrap_command(self):
        with patch("agent_orchestrator.skills.run", return_value="installed") as run:
            other = self.root / "empty"
            other.mkdir()
            skills.bootstrap(other)
            argv = run.call_args.args[0]
            self.assertEqual(argv[:5], ["npx", "--yes", "skills", "add", "https://github.com/vercel-labs/skills"])
            self.assertIn("find-skills", argv)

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

    def test_worker_limit_keeps_extra_tasks_queued(self):
        ids = [engine.add_task(self.store, self.project["id"], f"Independent task {i}", "implementation")
               for i in range(4)]
        with patch("agent_orchestrator.engine.start", return_value="r-fixture"):
            self.assertEqual(engine.enqueue(self.store, self.project["id"]), 3)
            self.assertEqual(self.store.task(ids[3])["status"], "queued")
            self.store.write("UPDATE tasks SET status='needs_review' WHERE id=?", (ids[0],))
            self.assertEqual(engine.pump(self.store), 1)
        branches = [task["branch"] for task in self.store.tasks()]
        self.assertEqual(len(set(branches)), 4)


if __name__ == "__main__":
    unittest.main()
