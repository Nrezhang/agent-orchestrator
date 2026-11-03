"""Codex execution, planning, worktrees and evidence-backed task transitions."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import skills
from .store import Store, dumps, uid

MAX_WORKERS = 3
PLAN = """You are the project lead in Agent Orchestrator. Read the project's instructions.
Use the assigned find-skills skill to discover suitable installed skills.
Inspect the repository and break the request into at most 12 independent tasks.
Every task MUST have a relevant, concrete installed skill from the catalog.
If an appropriate skill is missing, explain what to install; do not invent a skill.
Do not implement, spawn agents, commit, push or change files while planning.
Tasks run in separate worktrees from HEAD, so do not make tasks depend on each
other's unmerged changes. Put dependent steps together into a single task.
Return ONLY JSON: {"summary":"...","tasks":[{"title":"...",
"prompt":"specific scope and acceptance criteria", "skill":"installed-name"}]}.
Return an empty tasks array and explain missing prerequisites when blocked.
Installed skills (name -> SKILL.md path):
"""
WORKER = """You are a worker in Agent Orchestrator. Follow the assigned skill below and
the repository's instructions. Work only on your assigned task, inside this
worktree. Never spawn further agents. Run appropriate checks and report concrete
evidence. Do not merge or push. A final answer is a completion claim, not a
verification verdict. If a human decision is essential, finish with ONLY JSON
{"question":"your specific question"}; Agent Orchestrator will put it in the inbox.
"""
REVIEW = """You are an independent reviewer in Agent Orchestrator. Read the assigned
QA skill and repository instructions. Inspect ALL changes, including untracked
files, and acceptance criteria. Do not modify files, commit or push.
Do not assume another agent's completion statement is evidence.
Return ONLY JSON: {"verdict":"pass" or "fail", "findings":["..."]}.
Use pass only when the scope is met and no blocking findings remain.
"""


def git(cwd: str | Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if proc.returncode:
        raise ValueError(proc.stderr.strip() or "Git command failed")
    return proc.stdout.strip()


def project(store: Store, directory: Path) -> dict:
    """Register one lead per canonical Git checkout."""
    root = Path(git(directory.resolve(), "rev-parse", "--show-toplevel")).resolve()
    git(root, "rev-parse", "HEAD")
    id_, now = uid("p-"), time.time()
    store.db.execute("BEGIN IMMEDIATE")
    with store.db:
        found = store.rows("SELECT * FROM projects WHERE path=?", (str(root),))
        if found:
            return found[0]
        store.db.execute("INSERT INTO projects VALUES(?,?,?)", (id_, str(root), root.name))
        store.db.execute("""INSERT INTO chats
            (id,project,name,role,skill,skill_path,cwd,created,updated)
            VALUES(?,?,?,?,?,?,?,?,?)""", (uid("c-"), id_, "Lead", "lead", "find-skills",
                                          "", str(root), now, now))
    lead = store.one("SELECT * FROM chats WHERE project=? AND role='lead'", (id_,))
    store.message(lead["id"], "desk", "Describe your project, or use /plan to build a skill-assigned task list. "
                  "Start with /bootstrap to install find-skills and /setup to install role skills.")
    return store.one("SELECT * FROM projects WHERE id=?", (id_,))


def parse_json(text: str) -> dict:
    """Accept a JSON object, optionally wrapped in a single Markdown fence."""
    value = text.strip()
    if value.startswith("```json\n") and value.endswith("```"):
        value = value[8:-3]
    elif value.startswith("```\n") and value.endswith("```"):
        value = value[4:-3]
    obj = json.loads(value)
    if not isinstance(obj, dict):
        raise ValueError("Expected a JSON object")
    return obj


def import_plan(store: Store, chat: dict, text: str) -> int:
    obj = parse_json(text)
    tasks = obj.get("tasks")
    if not isinstance(tasks, list) or len(tasks) > 12:
        raise ValueError("Plan must contain at most 12 tasks")
    validated = []
    for task in tasks:
        if not isinstance(task, dict) or any(not isinstance(task.get(k), str) or
                                            not task[k].strip() for k in ("title", "prompt", "skill")):
            raise ValueError("Every task requires a title, prompt and installed skill")
        path = skills.resolve(Path(chat["cwd"]), task["skill"])
        validated.append((uid("t-"), chat["project"], task["title"][:200], task["prompt"][:16000],
                          task["skill"], str(path), time.time(), time.time()))
    with store.db:
        store.db.executemany("""INSERT INTO tasks
            (id,project,title,prompt,skill,skill_path,created,updated) VALUES(?,?,?,?,?,?,?,?)""", validated)
    if not tasks:
        store.question(chat["id"], str(obj.get("summary") or "Lead could not create a plan"))
    return len(tasks)


def add_task(store: Store, project_id: str, title: str, skill: str) -> str:
    proj = store.one("SELECT * FROM projects WHERE id=?", (project_id,))
    path = skills.resolve(Path(proj["path"]), skill)
    id_, now = uid("t-"), time.time()
    store.write("""INSERT INTO tasks (id,project,title,prompt,skill,skill_path,created,updated)
        VALUES(?,?,?,?,?,?,?,?)""", (id_, project_id, title, title, skill, str(path), now, now))
    return id_


def start(store: Store, chat_id: str, prompt: str, kind: str = "chat") -> str:
    """Reserve the run transactionally before creating a detached runner."""
    chat = store.chat(chat_id)
    if not prompt.strip():
        raise ValueError("A message is required")
    root = store.one("SELECT * FROM projects WHERE id=?", (chat["project"],))
    path = skills.resolve(Path(root["path"]), chat["skill"])
    run, now = uid("r-"), time.time()
    try:
        with store.db:
            store.db.execute("INSERT INTO runs(id,chat,prompt,kind,status,started) VALUES(?,?,?,?,?,?)",
                             (run, chat_id, prompt, kind, "running", now))
            store.db.execute("UPDATE chats SET status='running',skill_path=?,updated=? WHERE id=?",
                             (str(path), now, chat_id))
            if chat["role"] == "worker":
                store.db.execute("UPDATE tasks SET status='running',updated=? WHERE chat=?", (now, chat_id))
    except sqlite3.IntegrityError as exc:
        raise ValueError("This chat already has a running turn") from exc
    store.message(chat_id, "you", prompt)
    logs = store.root / "logs"
    logs.mkdir(exist_ok=True)
    env = os.environ.copy()
    env["AGENT_ORCHESTRATOR_HOME"] = str(store.root.resolve())
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent) + os.pathsep + env.get("PYTHONPATH", "")
    try:
        with (logs / f"{run}.log").open("w") as log:
            proc = subprocess.Popen([sys.executable, "-m", "agent_orchestrator", "_run", run],
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    start_new_session=True, env=env)
        store.write("UPDATE runs SET pid=? WHERE id=?", (proc.pid, run))
        threading.Thread(target=proc.wait, daemon=True).start()
    except OSError:
        store.write("UPDATE runs SET status='failed',ended=? WHERE id=?", (time.time(), run))
        store.write("UPDATE chats SET status='failed' WHERE id=?", (chat_id,))
        raise
    return run


def dispatch(store: Store, task_id: str) -> str:
    """Isolate every worker's writes on its own branch."""
    task = store.task(task_id)
    if task["status"] not in ("planned", "queued"):
        raise ValueError("Only planned tasks can be dispatched; resume its worker chat instead")
    proj = store.one("SELECT * FROM projects WHERE id=?", (task["project"],))
    path = skills.resolve(Path(proj["path"]), task["skill"])
    if git(proj["path"], "status", "--porcelain"):
        raise ValueError("Commit or stash project changes first; workers branch from committed HEAD")
    base = git(proj["path"], "rev-parse", "HEAD")
    store.db.execute("BEGIN IMMEDIATE")
    try:
        count = store.one("SELECT COUNT(*) n FROM tasks WHERE status IN ('preparing','running')")["n"]
        if count >= MAX_WORKERS:
            raise ValueError(f"Worker limit reached ({MAX_WORKERS}); remaining tasks can be queued")
        cur = store.db.execute("UPDATE tasks SET status='preparing' WHERE id=? AND status IN ('planned','queued')", (task_id,))
        if cur.rowcount != 1:
            raise ValueError("Task has already been dispatched")
        store.db.commit()
    except (ValueError, sqlite3.Error):
        store.db.rollback()
        raise
    branch = "orchestrator/" + task_id
    cwd = store.root / "worktrees" / task_id
    cwd.parent.mkdir(exist_ok=True)
    try:
        git(proj["path"], "worktree", "add", "-b", branch, str(cwd), "HEAD")
        lead = store.one("SELECT * FROM chats WHERE project=? AND role='lead'", (proj["id"],))
        chat, now = uid("c-"), time.time()
        with store.db:
            store.db.execute("""INSERT INTO chats
                (id,project,parent,name,role,skill,skill_path,cwd,branch,created,updated)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (chat, proj["id"], lead["id"], task["title"],
                    "worker", task["skill"], str(path), str(cwd), branch, now, now))
            store.db.execute("UPDATE tasks SET chat=?,status='running',branch=?,base=?,updated=? WHERE id=?",
                             (chat, branch, base, now, task_id))
        start(store, chat, task["prompt"])
        return chat
    except (ValueError, OSError):
        store.write("UPDATE tasks SET status=? WHERE id=?",
                    ("blocked" if cwd.exists() else "planned", task_id))
        raise


def fingerprint(cwd: str) -> tuple[str, str]:
    """Hash HEAD, tracked diff and untracked contents so old evidence cannot certify new code."""
    head = git(cwd, "rev-parse", "HEAD")
    diff = subprocess.check_output(["git", "diff", "HEAD", "--binary", "--no-ext-diff", "--no-textconv"], cwd=cwd)
    digest = hashlib.sha256(diff)
    names = subprocess.check_output(["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=cwd)
    for raw in sorted(n for n in names.split(b"\0") if n):
        file = Path(cwd) / os.fsdecode(raw)
        digest.update(raw + b"\0")
        if file.is_symlink():
            digest.update(os.readlink(file).encode())
        elif file.is_file():
            with file.open("rb") as stream:
                for block in iter(lambda: stream.read(65536), b""):
                    digest.update(block)
    return head, digest.hexdigest()


def certify(store: Store, task_id: str) -> bool:
    task = store.task(task_id)
    if not task["chat"]:
        return False
    worker = store.chat(task["chat"])
    if worker["status"] == "running":
        return False
    head, fp = fingerprint(worker["cwd"])
    check = store.rows("SELECT * FROM checks WHERE task=? ORDER BY id DESC LIMIT 1", (task_id,))
    review = store.rows("SELECT * FROM reviews WHERE task=? ORDER BY id DESC LIMIT 1", (task_id,))
    valid = bool(check and review and check[0]["exit_code"] == 0 and review[0]["verdict"] == "pass" and
                 all(row["revision"] == head and row["fingerprint"] == fp for row in (check[0], review[0])))
    if valid:
        store.write("UPDATE tasks SET status='verified',updated=? WHERE id=?", (time.time(), task_id))
        store.write("UPDATE inbox SET closed=? WHERE chat=? AND question LIKE 'Review required:%'",
                    (time.time(), task["chat"]))
    elif task["status"] == "verified":
        store.write("UPDATE tasks SET status='needs_review',updated=? WHERE id=?", (time.time(), task_id))
    return valid


def verify(store: Store, task_id: str, argv: list[str], timeout: int = 300) -> int:
    task = store.task(task_id)
    if not task["chat"] or not argv:
        raise ValueError("Dispatch a task, then supply a check command")
    chat = store.chat(task["chat"])
    if chat["status"] == "running":
        raise ValueError("Wait for the worker before verifying")
    before = fingerprint(chat["cwd"])
    try:
        proc = subprocess.run(argv, cwd=chat["cwd"], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=timeout)
        rc, output = proc.returncode, proc.stdout
    except subprocess.TimeoutExpired:
        rc, output = 124, "Verification timed out"
    after = fingerprint(chat["cwd"])
    if before != after:
        rc, output = 125, output + "\nCheck changed the source tree; rerun against stable code."
    store.write("""INSERT INTO checks(task,command,exit_code,output,revision,fingerprint,ts)
        VALUES(?,?,?,?,?,?,?)""", (task_id, dumps(argv), rc, output[-100000:], *after, time.time()))
    store.message(chat["id"], "check", f"exit {rc}: {dumps(argv)}\n{output[-12000:]}")
    certify(store, task_id)
    return rc


def review(store: Store, task_id: str, skill: str) -> str:
    task = store.task(task_id)
    if not task["chat"]:
        raise ValueError("Dispatch a worker before requesting a review")
    worker = store.chat(task["chat"])
    if worker["status"] == "running":
        raise ValueError("Wait for the worker before reviewing")
    proj = store.one("SELECT * FROM projects WHERE id=?", (task["project"],))
    path = skills.resolve(Path(proj["path"]), skill)
    id_, now = uid("c-"), time.time()
    store.write("""INSERT INTO chats
        (id,project,parent,name,role,skill,skill_path,cwd,branch,created,updated)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (id_, task["project"], worker["id"], "Review: " + task["title"],
            "reviewer", skill, str(path), worker["cwd"], worker["branch"], now, now))
    prompt = f"Task: {task_id}\nAcceptance criteria: {task['prompt']}\n"
    prompt += f"Review ALL changes since base commit {task['base']}: git diff {task['base']}, plus untracked files."
    return start(store, id_, prompt, "review:" + task_id)


def codex_argv(chat: dict) -> list[str]:
    sandbox = "workspace-write" if chat["role"] == "worker" else "read-only"
    argv = ["codex", "-c", f'sandbox_mode="{sandbox}"', "-c", 'approval_policy="never"', "exec"]
    if chat["thread"]:
        argv += ["resume", chat["thread"]]
    return argv + ["--json", "-"]


def event_text(item: dict) -> str:
    kind = item.get("type", "event")
    if kind == "command_execution":
        return f"$ {item.get('command', '')}\n{item.get('aggregated_output', '')}"[-16000:]
    if kind == "file_change":
        return "Changes: " + dumps(item.get("changes", []))
    return str(item.get("text") or item.get("message") or kind)[:1_000_000]


def run(store: Store, run_id: str) -> None:
    """Detached runner survives a closed console and persists every visible event."""
    job = store.one("SELECT * FROM runs WHERE id=?", (run_id,))
    chat = store.chat(job["chat"])
    code, completed, final, proc = 1, False, "", None
    review_before = fingerprint(chat["cwd"]) if job["kind"].startswith("review:") else None
    try:
        instruction = Path(chat["skill_path"]).read_text()
        prefix = WORKER if chat["role"] == "worker" else REVIEW if chat["role"] == "reviewer" else (
            "You are the project lead. Inspect and advise; do not implement, spawn, merge or push.\n")
        if job["kind"] in ("plan", "autoplan"):
            available = {k: str(v) for k, v in skills.catalog(Path(chat["cwd"])).items()}
            prefix = PLAN + dumps(available) + "\n"
        prompt = prefix + f"\nAssigned skill: {chat['skill']}\nSource: {chat['skill_path']}\n" + instruction
        prompt += "\n\nHuman request:\n" + job["prompt"]
        store.message(chat["id"], "desk", f"Using {chat['skill']} | {chat['branch'] or 'project lead'}")
        env = os.environ.copy()
        env["CODEX_HOME"] = str(Path(env.get("CODEX_HOME") or Path.home() / ".codex"))
        with (store.root / "logs" / f"{run_id}.stderr").open("w") as stderr:
            proc = subprocess.Popen(codex_argv(chat), cwd=chat["cwd"], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=stderr, text=True, env=env)
            proc.stdin.write(prompt)
            proc.stdin.close()
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "thread.started":
                    store.write("UPDATE chats SET thread=? WHERE id=?", (event.get("thread_id"), chat["id"]))
                elif kind == "item.started":
                    item = event.get("item", {})
                    if isinstance(item, dict) and item.get("type") == "command_execution":
                        store.message(chat["id"], "tool", "Running: " + str(item.get("command", ""))[:4000])
                elif kind == "item.completed":
                    item = event.get("item", {})
                    if not isinstance(item, dict):
                        continue
                    role = "agent" if item.get("type") == "agent_message" else "tool"
                    text = event_text(item)
                    store.message(chat["id"], role, text)
                    if role == "agent":
                        final = text
                elif kind == "turn.completed":
                    completed = True
                    usage = event.get("usage") or {}
                    if isinstance(usage, dict):
                        counts = [usage.get(key, 0) for key in ("input_tokens", "cached_input_tokens", "output_tokens")]
                        counts = [value if type(value) is int and value >= 0 else 0 for value in counts]
                        cost = estimate_cost(store, counts)
                        store.write("""UPDATE runs SET input_tokens=?,cached_tokens=?,output_tokens=?,cost=?
                            WHERE id=?""", (*counts, cost, run_id))
                elif kind in ("error", "turn.failed"):
                    store.message(chat["id"], "error", str(event.get("message") or event.get("error") or event))
            code = proc.wait()
        if code != 0 or not completed:
            raise ValueError(f"Codex ended without a successful turn (exit {code}). See logs/{run_id}.stderr")
        if job["kind"] in ("plan", "autoplan"):
            count = import_plan(store, chat, final)
            store.message(chat["id"], "desk", f"{count} tasks added. /tasks to inspect; /dispatch TASK_ID to run.")
            if job["kind"] == "autoplan":
                enqueue(store, chat["project"])
        elif job["kind"].startswith("review:"):
            task_id = job["kind"].split(":", 1)[1]
            obj = parse_json(final)
            if obj.get("verdict") not in ("pass", "fail") or not isinstance(obj.get("findings"), list):
                raise ValueError("Reviewer returned an invalid verdict")
            after = fingerprint(chat["cwd"])
            verdict = obj["verdict"] if after == review_before else "fail"
            if obj["findings"]:
                verdict = "fail"
            store.write("""INSERT INTO reviews(task,chat,verdict,revision,fingerprint,ts)
                VALUES(?,?,?,?,?,?)""", (task_id, chat["id"], verdict, *after, time.time()))
            certify(store, task_id)
        elif chat["role"] == "worker":
            store.write("UPDATE tasks SET status='needs_review',updated=? WHERE chat=?", (time.time(), chat["id"]))
            store.question(chat["id"], "Review required: worker finished; run /verify and /review before accepting.")
            try:
                question = parse_json(final).get("question")
            except (ValueError, json.JSONDecodeError):
                question = None
            if isinstance(question, str) and question.strip():
                store.question(chat["id"], question[:4000])
                store.write("UPDATE tasks SET status='blocked' WHERE chat=?", (chat["id"],))
        if chat["parent"]:
            store.message(chat["parent"], "desk", f"{chat['name']} ({chat['id']}) finished.\n{final[:6000]}")
        status = "idle" if chat["role"] == "lead" else "finished"
        store.write("UPDATE chats SET status=?,updated=? WHERE id=?", (status, time.time(), chat["id"]))
        store.write("UPDATE runs SET status='finished',ended=?,exit_code=? WHERE id=?", (time.time(), code, run_id))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        store.message(chat["id"], "error", str(exc))
        store.question(chat["id"], f"Run failed: {exc}")
        store.write("UPDATE runs SET status='failed',ended=?,exit_code=? WHERE id=?", (time.time(), code, run_id))
        store.write("UPDATE chats SET status='failed',updated=? WHERE id=?", (time.time(), chat["id"]))
        store.write("UPDATE tasks SET status='blocked' WHERE chat=?", (chat["id"],))
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        pump(store)


def enqueue(store: Store, project_id: str) -> int:
    """Queue independent tasks; detached runners keep the queue moving."""
    store.write("UPDATE tasks SET status='queued' WHERE project=? AND status='planned'", (project_id,))
    return pump(store)


def pump(store: Store) -> int:
    started = 0
    for task in store.rows("SELECT * FROM tasks WHERE status='queued' ORDER BY created"):
        count = store.one("SELECT COUNT(*) n FROM tasks WHERE status IN ('preparing','running')")["n"]
        if count >= MAX_WORKERS:
            break
        try:
            dispatch(store, task["id"])
            started += 1
        except (ValueError, OSError) as exc:
            if "limit reached" in str(exc) or "already been dispatched" in str(exc):
                continue
            store.write("UPDATE tasks SET status='blocked' WHERE id=?", (task["id"],))
            lead = store.one("SELECT * FROM chats WHERE project=? AND role='lead'", (task["project"],))
            store.question(lead["id"], f"Could not dispatch {task['id']}: {exc}")
    return started


def estimate_cost(store: Store, counts: list[int]) -> float | None:
    """User-supplied per-million rates only; unknown pricing stays unknown."""
    path = store.root / "rates.json"
    if not path.is_file():
        return None
    import math
    try:
        rates = json.loads(path.read_text())
        values = [float(rates[k]) for k in ("input", "cached_input", "output")]
        if any(not math.isfinite(n) or n < 0 for n in values):
            return None
        uncached = max(0, counts[0] - counts[1])
        return sum(a * b for a, b in zip((uncached, counts[1], counts[2]), values)) / 1_000_000
    except (ValueError, KeyError, TypeError):
        return None


def recover(store: Store) -> int:
    """Mark interrupted runners without signalling possibly recycled process IDs."""
    count = 0
    for run_ in store.rows("SELECT * FROM runs WHERE status='running'"):
        if not run_["pid"] and time.time() - run_["started"] < 30:
            continue
        try:
            if run_["pid"]:
                os.kill(run_["pid"], 0)
                continue
        except ProcessLookupError:
            pass
        except PermissionError:
            continue
        store.write("UPDATE runs SET status='interrupted',ended=? WHERE id=?", (time.time(), run_["id"]))
        store.write("UPDATE chats SET status='interrupted' WHERE id=?", (run_["chat"],))
        store.write("UPDATE tasks SET status='blocked' WHERE chat=?", (run_["chat"],))
        store.question(run_["chat"], "Runner was interrupted. Inspect the worker tree and resume this chat.")
        count += 1
    return count
