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
from .inbox import require_task_action
from .store import Store, dumps, uid

MAX_LEAD_ROUNDS = 6
MAX_QUESTION_ROUNDS = 3
PLAN = """You are the engineering lead in Agent Orchestrator. Understand the user's intent.
Read project instructions and inspect the code. Answer explanation/inspection questions
with {"summary":"your answer", "tasks":[]}; no specialty skill is needed for answers.
For implementation, break the request into independent tasks. Own architecture
and shared API/data contracts in the plan, and include those contracts in every task prompt.
Choose meaningful specialist task titles, e.g. UI: voice capture, Backend: transcription.
Every task MUST use a real installed skill. Role labels are not skill assignments.
Do not stop merely because a skill is missing. Request discovery/installation below.
You are authorized to select and install relevant skills. Follow find-skills source quality
guidance: inspect sources and reputation; do not treat search results as proof of quality.
Do not implement, spawn agents, commit, push or change project files while planning.
Tasks run in separate worktrees from HEAD; group dependent implementation in one task.
Do not create fake parallel architecture/QA tasks that require unmerged worker changes.
Independent QA reviewers will inspect each worker's actual worktree after completion.
Return ONLY ONE of these JSON objects:
{"summary":"answer or plan", "tasks":[{"title":"...", "prompt":"scope, contracts, acceptance criteria and tests", "skill":"installed-name", "definition_of_done":"observable acceptance criteria and required checks"}], "review_skill":"installed QA skill"}
{"summary":"Finding specialists", "searches":["specific domain query"]}
{"summary":"Installing specialists", "installs":[{"source":"https://github.com/OWNER/REPO", "skill":"name", "reason":"fit and source quality evidence"}]}
At most 4 searches or installs per round. At most 6 rounds total. Never invent sources.
For builds, include an installed independent QA review_skill. Use searches to find one.
Ask a concrete question only if genuinely blocked: {"summary":"...", "question":"...", "tasks":[]}.
A missing skill alone is not a reason to ask the user to do setup.
For builds use {"features":[{"title":"user-facing feature name","criteria":"observable end-to-end acceptance criteria","tasks":[...]}],"review_skill":"installed QA skill"}. Task objects use the fields above. Default to one feature per user-facing outcome. A dashboard search UI and its API are tasks in one feature PR. Plan those tasks first; Overseer dispatches them after recording the plan.
If you recommend independently mergeable features for one request, return the proposed feature groups with titles and concrete criteria. Overseer will show the split to the user before recording or dispatching it. Use the user's own names for explicitly requested separate features. For a follow-up include the exact existing feature "id" in its group. Optional "depends_on" references an existing feature ID or an earlier feature title in this plan. If the target is ambiguous return a question and options [{"label":"feature name","value":"feature ID"}] plus tasks:[] and retain the original request in the question.
For status, repair, check, review or retry of existing work return {"operation":{"action":"status|repair|check|review|retry","feature":"existing ID","task":"optional existing ID","instructions":"optional repair direction"}}. Omit optional fields when not applicable. Never invent IDs or shell commands. /plan only prepares work.
Installed skills (name -> SKILL.md path):
"""
WORKER = """You are a worker in Agent Orchestrator. Follow the assigned skill below and
the repository's instructions. Work only on your assigned task, inside this
worktree. Share brief user-facing updates about your approach, next step, and checks.
Never spawn further agents. Run appropriate checks and report concrete
evidence. Do not merge or push. A final answer is a completion claim, not a
verification verdict. If a decision or clarification is needed, finish with ONLY JSON
{"question":"your specific question"}; The lead will answer it or escalate a real product decision to the user.
"""
REVIEW = """You are an independent reviewer in Agent Orchestrator. Read the assigned
QA skill and repository instructions. Inspect ALL changes, including untracked
files, and acceptance criteria. Do not modify files, commit or push.
Do not assume another agent's completion statement is evidence.
Return ONLY JSON: {"verdict":"pass" or "fail", "findings":["..."]}.
Use pass only when the scope is met and no blocking findings remain.
If clarification is essential, return {"question":"..."}; the lead will handle it.
"""


def git(cwd: str | Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if proc.returncode:
        raise ValueError(proc.stderr.strip() or "Git command failed")
    return proc.stdout.strip()


def has_commit(directory: str | Path) -> bool:
    try:
        git(directory, "rev-parse", "--verify", "HEAD")
        return True
    except (ValueError, FileNotFoundError):
        return False


def project(store: Store, directory: Path) -> dict:
    """Register a folder, using the checkout root when Git is available."""
    root = directory.resolve()
    if not root.is_dir():
        raise ValueError("Open an existing directory")
    try:
        root = Path(git(root, "rev-parse", "--show-toplevel")).resolve()
    except (ValueError, FileNotFoundError):
        pass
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
    welcome = ("Describe your project, or use /plan to build a skill-assigned task list. "
               "Start with /bootstrap to install find-skills and /setup to install role skills.")
    if not has_commit(root):
        welcome = ("Ask me to inspect this folder and plan work for specialist agents. "
                   "Feature workers become available after a Git commit and skill setup.")
    store.message(lead["id"], "desk", welcome)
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
    from . import planning
    return planning.record(store, chat, parse_json(text), "Feature implementation")


def add_task(store: Store, project_id: str, title: str, skill: str) -> str:
    store.one("SELECT id FROM projects WHERE id=?", (project_id,))
    path = skills.resolve(skill)
    id_, now = uid("t-"), time.time()
    store.write("""INSERT INTO tasks (id,project,title,prompt,skill,skill_path,created,updated)
        VALUES(?,?,?,?,?,?,?,?)""", (id_, project_id, title, title, skill, str(path), now, now))
    return id_


class BusyTurn(ValueError):
    """The target can accept this message on a later turn."""


def start(store: Store, chat_id: str, prompt: str, kind: str = "chat", question_id: str | None = None, decision_answer: str | None = None, queued_id: int | None = None, inbox_id: int | None = None, repair_item: int | None = None, review_item: int | None = None) -> str:
    """Reserve the run transactionally before creating a detached runner."""
    chat = store.chat(chat_id)
    requested_kind = kind
    if not prompt.strip():
        raise ValueError("A message is required")
    if chat["role"] == "lead" and not has_commit(chat["cwd"]):
        if kind == "plan":
            raise ValueError("Feature planning requires a Git repository with a commit; send a plain message to inspect or create a project first.")
        kind = "workspace"
    path = "" if kind == "workspace" or chat["role"] == "lead" else skills.resolve(chat["skill"])
    run, now = uid("r-"), time.time()
    try:
        store.db.execute("BEGIN IMMEDIATE")
        with store.db:
            if queued_id is not None:
                reserved = store.db.execute("UPDATE lead_queue SET reserved_run=? WHERE id=? AND chat=? AND prompt=? AND kind=? AND reserved_run IS NULL",
                                            (run, queued_id, chat_id, prompt, requested_kind)).rowcount
                if not reserved:
                    raise ValueError("Queued message already consumed")
                queued_question = store.one("SELECT question_id FROM lead_queue WHERE id=?", (queued_id,))["question_id"]
                if queued_question:
                    claimed = store.db.execute("""UPDATE lead_questions SET status='answered',response_run=?
                        WHERE id=? AND worker=? AND status='queued' AND response_run IS NULL""",
                        (run, queued_question, chat_id)).rowcount
                    if not claimed:
                        raise ValueError("This queued answer is no longer pending")
            if chat["role"] in ("worker", "reviewer"):
                worker = chat_id if chat["role"] == "worker" else chat["parent"]
                busy = store.rows("""SELECT f.id FROM features f JOIN tasks t ON t.feature=f.id OR t.id=f.integration_task
                    WHERE t.chat=? AND f.status IN ('integrating','publishing')""", (worker,))
                if busy:
                    raise BusyTurn("Wait for feature integration or publication to finish")
                if worker and store.rows("""SELECT r.id FROM runs r JOIN chats c ON c.id=r.chat
                        WHERE r.status='running' AND c.id!=? AND (c.id=? OR c.parent=?)""",
                        (chat_id, worker, worker)):
                    raise BusyTurn("Wait for the active worker or reviewer of this task")
            if review_item is not None:
                require_task_action(store, chat["parent"], review_item, 'review')
            if repair_item is not None:
                item = require_task_action(store, chat_id, repair_item, 'repair')
                if item.get('failed_check'):
                    check = store.one("SELECT * FROM checks WHERE id=?", (item['failed_check'],))
                    if fingerprint(chat["cwd"]) != (check["revision"], check["fingerprint"]):
                        raise ValueError("Run the check again against the current code before requesting this repair")
                    prompt += f"\nFailed check (exit {check['exit_code']}): {check['command']}\n{check['output'][-12000:]}"
                store.db.execute("UPDATE inbox SET closed=? WHERE id=?", (now, repair_item))
            if kind.startswith("mediate:"):
                claimed = store.db.execute("UPDATE lead_questions SET status='routing' WHERE id=? AND status='pending'", (kind.split(":", 1)[1],)).rowcount
                if not claimed:
                    raise ValueError("Question mediation is already being handled")
            store.db.execute("INSERT INTO runs(id,chat,prompt,kind,status,started,pid) VALUES(?,?,?,?,?,?,?)",
                             (run, chat_id, prompt, kind, "running", now, os.getpid() if queued_id is not None else None))
            if question_id:
                claimed = store.db.execute("UPDATE lead_questions SET response_run=?,status=CASE WHEN status='awaiting_user' THEN 'answering' ELSE status END WHERE id=? AND worker=? AND status IN ('routing','answering','awaiting_user') AND response_run IS NULL", (run, question_id, chat_id)).rowcount
                if not claimed:
                    raise ValueError("Question reply is already being handled")
                if decision_answer is not None:
                    if not store.db.execute("""UPDATE inbox SET answer=? WHERE id=? AND closed IS NULL
                            AND id=(SELECT inbox_id FROM lead_questions WHERE id=? AND lead=inbox.chat)
                            AND chat IN (SELECT id FROM chats WHERE project=?)""",
                            (decision_answer, inbox_id, question_id, chat['project'])).rowcount:
                        raise ValueError("This worker decision is no longer open")
            elif inbox_id is not None:
                if not store.db.execute("UPDATE inbox SET answer=?,closed=? WHERE id=? AND chat=? AND closed IS NULL",
                                        (prompt, now, inbox_id, chat_id)).rowcount:
                    raise ValueError("This inbox item is no longer open")
            store.db.execute("UPDATE chats SET status='running',skill_path=?,updated=? WHERE id=?",
                             (str(path), now, chat_id))
            if chat["role"] == "worker":
                if queued_id is not None:
                    store.db.execute("UPDATE automatic_reviews SET attempted=0 WHERE task IN (SELECT id FROM tasks WHERE chat=?)", (chat_id,))
                store.db.execute("UPDATE tasks SET status='running',updated=? WHERE chat=?", (now, chat_id))
    except sqlite3.IntegrityError as exc:
        raise BusyTurn("This chat already has a running turn") from exc
    if queued_id is None:
        store.message(chat_id, "desk" if kind.startswith("mediate:") else "you",
                      "Considering a worker question…" if kind.startswith("mediate:") else prompt)
    logs = store.root / "logs"
    env = os.environ.copy()
    env["AGENT_ORCHESTRATOR_HOME"] = str(store.root.resolve())
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent) + os.pathsep + env.get("PYTHONPATH", "")
    try:
        logs.mkdir(exist_ok=True)
        with (logs / f"{run}.log").open("w") as log:
            proc = subprocess.Popen([sys.executable, "-m", "agent_orchestrator", "_run", run],
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    start_new_session=True, env=env)
        store.write("UPDATE runs SET pid=? WHERE id=?", (proc.pid, run))
        threading.Thread(target=proc.wait, daemon=True).start()
    except OSError as exc:
        with store.db:
            store.db.execute("UPDATE runs SET status='failed',ended=? WHERE id=?", (time.time(), run))
            store.db.execute("UPDATE chats SET status='failed' WHERE id=?", (chat_id,))
            store.db.execute("UPDATE tasks SET status='blocked' WHERE chat=?", (chat_id,))
            if repair_item is not None:
                store.db.execute("UPDATE inbox SET closed=NULL WHERE id=? AND closed=?", (repair_item, now))
            if queued_id is not None:
                from . import lead_chat
                lead_chat.fail_queued(store, store.one("SELECT * FROM lead_queue WHERE reserved_run=?", (run,)), exc)
        if question_id:
            recover_questions(store)
        elif inbox_id is not None:
            store.write("UPDATE inbox SET answer=NULL,closed=NULL WHERE id=? AND closed=?", (inbox_id, now))
        raise
    return run


def dispatch(store: Store, task_id: str) -> str:
    """Isolate every worker's writes on its own branch."""
    task = store.task(task_id)
    if task["status"] not in ("planned", "queued"):
        raise ValueError("Task has already been dispatched or blocked; resume its worker chat instead")
    proj = store.one("SELECT * FROM projects WHERE id=?", (task["project"],))
    if not has_commit(proj["path"]):
        raise ValueError("Feature workers require a Git repository with at least one commit. Use the lead chat to create a project first.")
    path = skills.resolve(task["skill"])
    if git(proj["path"], "status", "--porcelain"):
        raise ValueError("Commit or stash project changes first; workers branch from committed HEAD")
    base = task["base"] or git(proj["path"], "rev-parse", "HEAD")
    if task.get("feature") and store.one("SELECT status FROM features WHERE id=?", (task["feature"],))["status"] == "waiting":
        raise ValueError("Waiting for the prerequisite feature PR to merge")
    store.db.execute("BEGIN IMMEDIATE")
    try:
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
        git(proj["path"], "worktree", "add", "-b", branch, str(cwd), base)
        lead = store.one("SELECT * FROM chats WHERE project=? AND role='lead'", (proj["id"],))
        chat, now = uid("c-"), time.time()
        with store.db:
            store.db.execute("""INSERT INTO chats
                (id,project,parent,name,role,skill,skill_path,cwd,branch,created,updated)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (chat, proj["id"], lead["id"], task["title"],
                    "worker", task["skill"], str(path), str(cwd), branch, now, now))
            store.db.execute("UPDATE tasks SET chat=?,status='preparing',branch=?,base=?,updated=? WHERE id=?",
                             (chat, branch, base, now, task_id))
        start(store, chat, task["prompt"] + ("\n\nDefinition of done:\n" + task["definition_of_done"] if task["definition_of_done"] else ""))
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


def operator_verify(store: Store, task_id: str, argv: list[str], *, check_item=None) -> int:
    """Serialize an operator's check with integration and publication of that feature."""
    from . import features
    owner = store.rows("""SELECT f.id FROM features f JOIN tasks t ON t.feature=f.id OR t.id=f.integration_task
                          WHERE t.id=?""", (task_id,))
    if owner:
        with features.locked(store, owner[0]["id"]) as acquired:
            if not acquired:
                raise ValueError("Wait for feature integration or publication before running a check")
            return verify(store, task_id, argv, check_item=check_item)
    return verify(store, task_id, argv, check_item=check_item)


def verify(store: Store, task_id: str, argv: list[str], timeout: int = 300, *, check_item=None) -> int:
    task = store.task(task_id)
    if not task["chat"] or not argv:
        raise ValueError("Dispatch a task, then supply a check command")
    chat = store.chat(task["chat"])
    if chat["status"] == "running":
        raise ValueError("Wait for the worker before verifying")
    before = fingerprint(chat["cwd"])
    with store.db:
        if check_item is not None:
            # Serialize the pending-item check and process launch, then release the ledger.
            store.db.execute("BEGIN IMMEDIATE")
            require_task_action(store, chat['id'], check_item, 'check')
        proc = subprocess.Popen(argv, cwd=chat["cwd"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    with proc:
        try:
            output, _ = proc.communicate(timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            proc.kill()
            rc, output = 124, "Verification timed out"
        except BaseException:
            proc.kill()
            raise
    after = fingerprint(chat["cwd"])
    if before != after:
        rc, output = 125, output + "\nCheck changed the source tree; rerun against stable code."
    store.write("""INSERT INTO checks(task,command,exit_code,output,revision,fingerprint,ts)
        VALUES(?,?,?,?,?,?,?)""", (task_id, dumps(argv), rc, output[-100000:], *after, time.time()))
    store.message(chat["id"], "check", f"exit {rc}: {dumps(argv)}\n{output[-12000:]}")
    certify(store, task_id)
    return rc


def review(store: Store, task_id: str, skill: str, review_item=None) -> str:
    task = store.task(task_id)
    if not task["chat"]:
        raise ValueError("Dispatch a worker before requesting a review")
    worker = store.chat(task["chat"])
    if worker["status"] == "running":
        raise ValueError("Wait for the worker before reviewing")
    path = skills.resolve(skill)
    id_, now = uid("c-"), time.time()
    store.write("""INSERT INTO chats
        (id,project,parent,name,role,skill,skill_path,cwd,branch,created,updated)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (id_, task["project"], worker["id"], "Review: " + task["title"],
            "reviewer", skill, str(path), worker["cwd"], worker["branch"], now, now))
    prompt = f"Task: {task_id}\nAcceptance criteria: {task['prompt']}\nDefinition of done: {task['definition_of_done']}\n"
    prompt += f"Review ALL changes since base commit {task['base']}: git diff {task['base']}, plus untracked files."
    try:
        return start(store, id_, prompt, "review:" + task_id, review_item=review_item)
    except ValueError:
        if not store.rows("SELECT id FROM runs WHERE chat=?", (id_,)):
            store.write("DELETE FROM chats WHERE id=?", (id_,))
        raise


def model_policy(root: Path, role: str) -> dict:
    """Read explicit role overrides; omitted models use Codex's configuration."""
    path = root / "models.json"
    try:
        config = json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read model settings from {path}: {exc}") from exc
    roles = {"lead": "high", "worker": "medium", "reviewer": "medium"}
    if not isinstance(config, dict) or set(config) - set(roles):
        raise ValueError("models.json must contain only lead, worker and reviewer settings")
    for name, settings in config.items():
        if not isinstance(settings, dict) or set(settings) - {"model", "reasoning_effort"}:
            raise ValueError(f"models.json {name} accepts only model and reasoning_effort")
        for key, value in settings.items():
            if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
                raise ValueError(f"models.json {name}.{key} must be a nonempty single-line string")
    return {"reasoning_effort": roles[role], **config.get(role, {})}


def codex_argv(chat: dict, workspace: bool = False, policy: dict | None = None) -> list[str]:
    sandbox = "workspace-write" if chat["role"] == "worker" else "read-only"
    argv = ["codex", "-c", f'sandbox_mode="{sandbox}"', "-c", 'approval_policy="never"', "-c", "features.multi_agent=false", "-c", "features.multi_agent_v2=false"]
    for key, value in (policy or {}).items():
        argv += ["-c", ("model_reasoning_effort" if key == "reasoning_effort" else key) + "=" + json.dumps(value)]
    argv += ["exec"]
    if chat["thread"]:
        argv += ["resume", chat["thread"]]
    return argv + (["--skip-git-repo-check"] if workspace else []) + ["--json", "-"]


def event_text(item: dict) -> str:
    kind = item.get("type", "event")
    if kind == "command_execution":
        return f"$ {item.get('command', '')}\n{item.get('aggregated_output', '')}"[-16000:]
    if kind == "file_change":
        return "Changes: " + dumps(item.get("changes", []))
    return str(item.get("text") or item.get("message") or kind)[:1_000_000]


def run(store: Store, run_id: str) -> None:
    """Detached runner survives a closed console and persists every visible event."""
    with store.db:
        if not store.db.execute("UPDATE runs SET pid=? WHERE id=? AND status='running'", (os.getpid(), run_id)).rowcount:
            return
        reserved = store.rows("SELECT * FROM lead_queue WHERE reserved_run=?", (run_id,))
    queued = reserved[0] if reserved else None
    job = store.one("SELECT * FROM runs WHERE id=?", (run_id,))
    chat = store.chat(job["chat"])
    from . import lead_actions, planning
    worker_done, failed_review = None, None
    code, completed, final, proc = 1, False, "", None
    try:
        review_before = fingerprint(chat["cwd"]) if job["kind"].startswith("review:") else None
        policy = model_policy(store.root, chat["role"])
        if job["kind"] in ("plan", "autoplan"):
            if "find-skills" not in skills.catalog():
                store.message(chat["id"], "desk", "Preparing skill discovery…")
                skills.bootstrap()
            chat["skill_path"] = str(skills.resolve("find-skills"))
            store.write("UPDATE chats SET skill_path=? WHERE id=?", (chat["skill_path"], chat["id"]))
        instruction = Path(chat["skill_path"]).read_text() if chat["skill_path"] else ""
        prefix = WORKER if chat["role"] == "worker" else REVIEW if chat["role"] == "reviewer" else (
            "You are the project lead. Inspect and advise; do not implement, spawn, merge or push.\n")
        if chat["role"] == "worker" and store.rows("""SELECT t.id FROM tasks t
                LEFT JOIN features f ON f.integration_task=t.id
                WHERE t.chat=? AND (t.feature IS NOT NULL OR f.id IS NOT NULL)""",(chat["id"],)):
            prefix += "List the exact intended changed source and test paths in your final JSON as {\"files\":[\"path\"],\"summary\":\"...\"}. Overseer commits them before verification. Inspect all untracked files. Keep secrets and generated artifacts out of your changes. Do not push.\n"
        if job["kind"] in ("plan", "autoplan"):
            available = {k: str(v) for k, v in skills.catalog().items()}
            prefix = PLAN + dumps(available) + "\nCurrent project state:\n" + lead_actions.context(store, chat["project"])
        prompt = prefix + f"\nAssigned skill: {chat['skill']}\nSource: {chat['skill_path']}\n" + instruction
        if job["kind"] == "workspace":
            prompt = ("You are the coordination-only lead in Agent Orchestrator. Follow local instructions. "
                      "Inspect files, clarify requirements, and plan specialist assignments. "
                      "Never write or edit code or project files, even if the user asks you to implement directly. "
                      "Do not spawn agents, initialize Git, commit, or push. "
                      "Worker dispatch requires a Git repository with an initial commit and installed skills. "
                      "Explain that prerequisite when implementation is requested; do not implement it yourself. "
                      "Handle engineering questions and escalate user decisions.\n")
        if job["kind"].startswith("mediate:"):
            prefix = ("You are the engineering lead handling a worker question. Use the user's vision, "
                      "prior decisions, task scope and repository to answer ordinary engineering choices. "
                      "Do not invent user preferences or approve spending, deployment, destructive changes, "
                      "or a material scope change. Escalate only a decision the user actually needs to make. "
                      "Do not modify files or spawn agents. Return ONLY JSON: "
                      "{\"answer\":\"concrete direction for the worker\"} or "
                      "{\"question\":\"concise user decision and recommendation\","
                      "\"options\":[{\"label\":\"choice shown to the user\",\"value\":\"answer for the worker\"}]}. "
                      "Supply two or three concise options when helpful; free-text answers remain available.\n")
            prompt = prefix
        prompt += "\n\nHuman request:\n" + job["prompt"]
        label = "Lead coordinator | current folder" if job["kind"] == "workspace" else f"Using {chat['skill']} | {chat['branch'] or 'project lead'}"
        store.message(chat["id"], "desk", label)
        store.message(chat["id"], "desk", f"Model: {policy.get('model', 'Codex configured default')} | Reasoning: {policy['reasoning_effort']}")
        env = os.environ.copy()
        env["CODEX_HOME"] = str(Path(env.get("CODEX_HOME") or Path.home() / ".codex"))
        for round_number in range(MAX_LEAD_ROUNDS):
            completed, final = False, ""
            chat = store.chat(chat["id"])
            with (store.root / "logs" / f"{run_id}.stderr").open("a") as stderr:
                proc = subprocess.Popen(codex_argv(chat, job["kind"] == "workspace", policy), cwd=chat["cwd"], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=stderr, text=True, env=env, start_new_session=True)
                if queued:
                    # Beyond this point a crash can leave provider acceptance unknown.
                    store.write("UPDATE lead_queue SET handoff_started=1 WHERE reserved_run=?", (run_id,))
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
                    if queued and kind in ("item.started", "item.completed", "turn.completed"):
                        with store.db:
                            store.db.execute("DELETE FROM lead_queue WHERE reserved_run=?", (run_id,))
                            store.message(chat["id"], "you", queued["prompt"], delivery_queue=queued["id"])
                        queued = None
                    if kind == "thread.started" and (not queued or not chat["thread"]):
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
                            cost = estimate_cost(store, counts, policy.get("model"))
                            store.write("""UPDATE runs SET input_tokens=input_tokens+?,cached_tokens=cached_tokens+?,output_tokens=output_tokens+?,cost=CASE WHEN ? IS NULL THEN NULL ELSE COALESCE(cost,0)+? END
                                WHERE id=?""", (*counts, cost, cost, run_id))
                    elif kind in ("error", "turn.failed"):
                        store.message(chat["id"], "error", str(event.get("message") or event.get("error") or event))
                code = proc.wait()
                proc.stdout.close()
            if code != 0 or not completed:
                raise ValueError(f"Codex ended without a successful turn (exit {code}). See logs/{run_id}.stderr")
            if job["kind"] not in ("plan", "autoplan"):
                break
            obj = parse_json(final)
            if "searches" not in obj and "installs" not in obj:
                break
            if round_number == MAX_LEAD_ROUNDS - 1:
                raise ValueError("Skill preparation reached its round limit. Inspect the lead conversation before retrying.")
            feedback = prepare_skills(Path(chat["cwd"]), obj)
            store.message(chat["id"], "desk", feedback)
            available = {k: str(v) for k, v in skills.catalog().items()}
            prompt = PLAN + dumps(available) + "\nDiscovery skill instructions:\n" + instruction + "\nDiscovery results:\n" + feedback + "\nCurrent project state:\n" + lead_actions.context(store, chat["project"]) + "\nOriginal request:\n" + job["prompt"]
        if job["kind"] in ("plan", "autoplan"):
            obj = parse_json(final)
            review_skill = obj.get("review_skill")
            if "review_skill" in obj and (not isinstance(review_skill, str) or not review_skill.strip()):
                raise ValueError("Plan review_skill must be a non-empty installed skill name")
            if (obj.get("tasks") or obj.get("features")) and job["kind"] == "autoplan" and not review_skill:
                review_skill = "verification-before-completion"
                if review_skill not in skills.catalog():
                    skills.install_managed("https://github.com/obra/superpowers", review_skill)
            if review_skill:
                skills.resolve(review_skill)
            if "operation" in obj:
                if job["kind"] == "plan" or obj.get("tasks") or obj.get("features"):
                    raise ValueError("Operations require a separate Lead request")
                store.message(chat["id"], "desk", lead_actions.execute(store, chat, obj["operation"]))
            else:
                count = planning.prepare(store, chat, obj, job)
                if count:
                    store.message(chat["id"], "desk", f"{count} tasks added. Use /features to see their progress.")
                    if job["kind"] == "autoplan":
                        pump(store)
        elif job["kind"].startswith("review:"):
            task_id = job["kind"].split(":", 1)[1]
            obj = parse_json(final)
            if isinstance(obj.get("question"), str) and obj["question"].strip():
                queue_question(store, chat, obj["question"])
            else:
                if obj.get("verdict") not in ("pass", "fail") or not isinstance(obj.get("findings"), list):
                    raise ValueError("Reviewer returned an invalid verdict")
                after = fingerprint(chat["cwd"])
                verdict = obj["verdict"] if after == review_before else "fail"
                if obj["findings"]:
                    verdict = "fail"
                reviewed = time.time()
                with store.db:
                    store.db.execute("""INSERT INTO reviews(task,chat,verdict,revision,fingerprint,ts)
                        VALUES(?,?,?,?,?,?)""", (task_id, chat["id"], verdict, *after, reviewed))
                    from .inbox import REVIEW_NOTICES
                    store.db.execute(f"""UPDATE inbox SET closed=? WHERE id IN
                        (SELECT id FROM ({REVIEW_NOTICES}) WHERE worker=? AND created<=?)""",
                        (reviewed, chat["parent"], reviewed))
                certify(store, task_id)
                if verdict == "fail":
                    failed_review = (task_id, [str(f) for f in obj["findings"]] or ["Reviewer did not pass the current revision"])
                    store.question(chat["id"], "QA found issues: " + "; ".join(str(finding) for finding in obj["findings"]) + ". Resume the worker with corrections, then request a new review.")
        elif job["kind"].startswith("mediate:"):
            resolve_worker_question(store, job["kind"].split(":", 1)[1], parse_json(final))
        elif chat["role"] == "worker":
            store.write("UPDATE tasks SET status='needs_review',updated=? WHERE chat=?", (time.time(), chat["id"]))
            try:
                result = parse_json(final)
                question = result.get("question")
            except (ValueError, json.JSONDecodeError):
                result, question = {}, None
            if isinstance(question, str) and question.strip():
                store.write("UPDATE tasks SET status='blocked' WHERE chat=?", (chat["id"],))
                queue_question(store, chat, question)
            else:
                if "files" in result:
                    planning.commit_reported_files(store, chat, result["files"])
                worker_done = store.one("SELECT id FROM tasks WHERE chat=?", (chat["id"],))["id"]
                store.question(chat["id"], "Review required: worker finished; run /verify and /review before accepting.")
        if chat["parent"]:
            store.message(chat["parent"], "desk", f"{chat['name']} ({chat['id']}) finished.\n{final[:6000]}")
        status = "idle" if chat["role"] == "lead" else "finished"
        store.write("UPDATE chats SET status=?,updated=? WHERE id=?", (status, time.time(), chat["id"]))
        store.write("UPDATE runs SET status='finished',ended=?,exit_code=? WHERE id=?", (time.time(), code, run_id))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        store.message(chat["id"], "error", str(exc))
        if job["kind"].startswith("mediate:"):
            item = store.one("SELECT * FROM lead_questions WHERE id=?", (job["kind"].split(":", 1)[1],))
            if item["status"] == "routing":
                escalate_question(store, item, f"Lead could not resolve this question: {exc}\n{item['question']}")
        elif queued:
            from . import lead_chat
            with store.db:
                lead_chat.fail_queued(store, queued, exc)
        elif proc is None and chat["role"] in ("worker", "reviewer"):
            from . import lead_chat
            lead_chat.delivery_failure(store, chat["id"], job["prompt"], exc)
        else:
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
                proc.wait()
        if proc is not None:
            for stream in (proc.stdin, proc.stdout):
                if stream is not None and not stream.closed:
                    stream.close()
        try:
            if worker_done:
                lead_actions.after_worker(store, worker_done)
            if failed_review:
                lead_actions.after_review(store, *failed_review)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            store.question(chat["id"], f"Workflow follow-up needs attention: {exc}")
        pump(store)


def enqueue(store: Store, project_id: str) -> int:
    """Queue independent tasks; detached runners keep the queue moving."""
    store.write("UPDATE tasks SET status='queued' WHERE project=? AND status='planned'", (project_id,))
    return pump(store)


def pump(store: Store) -> int:
    from . import features, lead_chat
    lead_chat.pump(store)
    pump_questions(store)
    pump_reviews(store)
    for item in store.rows("SELECT id FROM features WHERE status IN ('building','reviewing','waiting')"):
        features.advance(store, item["id"])
    started = 0
    for task in store.rows("SELECT t.* FROM tasks t LEFT JOIN features f ON t.feature=f.id WHERE t.status='queued' AND (f.id IS NULL OR f.status='building') ORDER BY t.created"):
        try:
            dispatch(store, task["id"])
            started += 1
        except (ValueError, OSError) as exc:
            if "already been dispatched" in str(exc):
                continue
            store.write("UPDATE tasks SET status='blocked' WHERE id=?", (task["id"],))
            lead = store.one("SELECT * FROM chats WHERE project=? AND role='lead'", (task["project"],))
            store.question(lead["id"], f"Could not dispatch {task['id']}: {exc}")
    return started


def estimate_cost(store: Store, counts: list[int], model: str | None = None) -> float | None:
    """User-supplied per-million rates only; unknown pricing stays unknown."""
    path = store.root / "rates.json"
    if not path.is_file():
        return None
    import math
    try:
        rates = json.loads(path.read_text())
        if model is not None:
            rates = rates["models"][model]
        values = [float(rates[k]) for k in ("input", "cached_input", "output")]
        if any(not math.isfinite(n) or n < 0 for n in values):
            return None
        uncached = max(0, counts[0] - counts[1])
        return sum(a * b for a, b in zip((uncached, counts[1], counts[2]), values)) / 1_000_000
    except (OSError, ValueError, KeyError, TypeError):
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
        with store.db:
            claimed = store.db.execute("UPDATE runs SET status='interrupted',ended=? WHERE id=? AND status='running' AND pid IS ?",
                                       (time.time(), run_["id"], run_["pid"])).rowcount
            if not claimed:
                continue
            store.db.execute("UPDATE chats SET status='interrupted' WHERE id=?", (run_["chat"],))
            store.db.execute("UPDATE tasks SET status='blocked' WHERE chat=?", (run_["chat"],))
            reserved = store.rows("SELECT * FROM lead_queue WHERE reserved_run=?", (run_["id"],))
            if reserved and reserved[0]["handoff_started"]:
                from . import lead_chat
                lead_chat.fail_queued(store, reserved[0], "Delivery is uncertain after interruption. Check the conversation before resending.")
            elif reserved:
                store.db.execute("UPDATE lead_queue SET reserved_run=NULL WHERE reserved_run=?", (run_["id"],))
                store.db.execute("UPDATE lead_questions SET status='queued',response_run=NULL WHERE response_run=?", (run_["id"],))
        count += 1
        if reserved:
            continue
        if run_["kind"].startswith("mediate:"):
            item = store.one("SELECT * FROM lead_questions WHERE id=?", (run_["kind"].split(":", 1)[1],))
            if item["status"] == "routing" and not item["response_run"]:
                escalate_question(store, item, "Lead was interrupted while considering: " + item["question"])
        else:
            store.question(run_["chat"], "Runner was interrupted. Inspect the worker tree and resume this chat.")
    recover_questions(store)
    from . import lead_chat
    lead_chat.pump(store)
    return count


def prepare_skills(root: Path, obj: dict) -> str:
    """Bounded operator-owned skill actions; no shell interpretation."""
    searches, installs = obj.get("searches", []), obj.get("installs", [])
    if not isinstance(searches, list) or not isinstance(installs, list) or not 1 <= len(searches) + len(installs) <= 4:
        raise ValueError("Expected one to four skill actions")
    results = []
    for query in searches:
        if not isinstance(query, str) or not query.strip() or len(query) > 200 or query.startswith("-"):
            raise ValueError("Invalid skill search")
        results.append(skills.run(["npx", "--yes", "skills", "find", query], root))
    for item in installs:
        if not isinstance(item, dict) or any(not isinstance(item.get(k), str) or not item[k].strip() for k in ("source", "skill", "reason")):
            raise ValueError("Skill installs require source, name and quality rationale")
        results.append(skills.install_managed(item["source"], item["skill"]))
    return "\n".join(results)


def pump_reviews(store: Store) -> None:
    for item in store.rows("SELECT a.*, t.chat FROM automatic_reviews a JOIN tasks t ON t.id=a.task JOIN chats c ON c.id=t.chat WHERE a.attempted=0 AND t.status='needs_review' AND c.status != 'running'"):
        with store.db:
            claimed = store.db.execute("UPDATE automatic_reviews SET attempted=1 WHERE task=? AND attempted=0", (item["task"],)).rowcount
        if not claimed:
            continue
        try:
            review(store, item["task"], item["skill"])
        except (ValueError, OSError) as exc:
            if "Wait for the worker" in str(exc):
                store.write("UPDATE automatic_reviews SET attempted=0 WHERE task=?", (item["task"],))
                continue
            store.question(item["chat"], f"Automatic review could not start: {exc}. Use /review to retry.")


def escalate_question(store: Store, item: dict, question: str, options=None) -> None:
    if options is not None and (not isinstance(options, list) or len(options) > 8
            or any(not isinstance(option, dict) or set(option) != {'label', 'value'}
                   or any(not isinstance(option[key], str) or not option[key].strip() or len(option[key]) > 1000
                          for key in ('label', 'value')) for option in options)):
        raise ValueError('Decision options require a short label and answer value')
    with store.db:
        claimed = store.db.execute("UPDATE lead_questions SET status='awaiting_user',response_run=NULL WHERE id=? AND status IN ('pending','routing') AND inbox_id IS NULL", (item["id"],)).rowcount
        if not claimed:
            return
        number = store.db.execute("INSERT INTO inbox(chat,question,created,category,options) VALUES(?,?,?,?,?)",
                                  (item["lead"], question, time.time(), 'decision', dumps(options or []))).lastrowid
        store.db.execute("UPDATE lead_questions SET inbox_id=? WHERE id=?", (number, item["id"]))
    store.message(item["lead"], "desk", "Decision needed: " + question + f"\nSelect decision #{number} above the composer, or use /answer {number} YOUR DECISION.")


def pump_questions(store: Store) -> None:
    for item in store.rows("SELECT q.* FROM lead_questions q JOIN chats c ON c.id=q.worker WHERE q.status='pending' AND c.status!='running' ORDER BY q.created"):
        if store.rows("SELECT id FROM runs WHERE chat=? AND status='running'", (item["lead"],)):
            continue
        rounds = store.one("SELECT COUNT(*) n FROM lead_questions WHERE worker=? AND status='answered'", (item["worker"],))["n"]
        if rounds >= MAX_QUESTION_ROUNDS:
            escalate_question(store, item, "The worker needs further guidance after several lead answers: " + item["question"])
            continue
        source = store.chat(item["worker"])
        task = store.one("SELECT title,prompt FROM tasks WHERE chat=?", (source["parent"] if source["role"] == "reviewer" else source["id"],))
        cutoff = store.chat(item['lead']).get('context_after', 0)
        vision = "\n".join(msg["role"] + ": " + msg["text"] for msg in store.transcript(item["lead"], 150)
                           if msg['id'] > cutoff and msg["role"] in ("you", "agent"))
        if len(vision) > 40000:
            vision = vision[:8000] + "\n[Earlier discussion omitted]\n" + vision[-32000:]
        prompt = f"User vision and prior decisions:\n{vision}\nTask: {task['title']}\nScope: {task['prompt']}\nWorker question: {item['question']}"
        try:
            start(store, item["lead"], prompt, "mediate:" + item["id"])
        except (ValueError, OSError) as exc:
            if "already has a running turn" in str(exc) or "already being handled" in str(exc):
                continue
            else:
                escalate_question(store, item, "Lead could not handle the worker question: " + str(exc) + "\n" + item["question"])


def resolve_worker_question(store: Store, question_id: str, response: dict) -> None:
    item = store.one("SELECT * FROM lead_questions WHERE id=? AND status='routing'", (question_id,))
    answer, question = response.get("answer"), response.get("question")
    if isinstance(answer, str) and answer.strip() and not question:
        resume_question_agent(store, item, "Lead direction for your question: " + item["question"] + "\n" + answer)
        store.write("UPDATE lead_questions SET status='answered' WHERE id=?", (question_id,))
    elif isinstance(question, str) and question.strip() and not answer:
        escalate_question(store, item, question, response.get('options'))
    else:
        raise ValueError("Lead must return an answer or a user decision question")


def answer_worker_decision(store: Store, question_id: str, answer: str, inbox_id: int | None = None) -> str:
    item = store.one("SELECT * FROM lead_questions WHERE id=? AND status='awaiting_user'", (question_id,))
    if inbox_id is not None and item["inbox_id"] != inbox_id:
        raise ValueError("This worker decision is no longer open")
    decision = store.one("SELECT question FROM inbox WHERE closed IS NULL AND id=?", (item["inbox_id"],))["question"]
    from . import lead_chat
    prompt = "Original question: " + item["question"] + "\nUser decision for: " + decision + "\n" + answer
    return lead_chat.submit(store, item["worker"], prompt, question=item, answer=answer)


def queue_question(store: Store, chat: dict, question: str) -> None:
    lead = store.one("SELECT id FROM chats WHERE project=? AND role='lead'", (chat["project"],))
    store.write("INSERT INTO lead_questions(id,worker,lead,question,created) VALUES(?,?,?,?,?)",
                (uid("q-"), chat["id"], lead["id"], question[:4000], time.time()))


def resume_question_agent(store: Store, item: dict, prompt: str, decision_answer: str | None = None) -> str:
    source = store.chat(item["worker"])
    return start(store, source["id"], prompt, agent_turn_kind(store, source), question_id=item["id"], decision_answer=decision_answer, inbox_id=item["inbox_id"])


def agent_turn_kind(store, chat):
    if chat["role"] == "reviewer":
        task = store.one("SELECT id FROM tasks WHERE chat=? AND project=?", (chat["parent"], chat["project"]))
        return "review:" + task["id"]
    return "chat"


def recover_questions(store: Store) -> None:
    for item in store.rows("SELECT * FROM lead_questions WHERE status IN ('routing','answering')"):
        if item["response_run"]:
            response = store.one("SELECT status FROM runs WHERE id=?", (item["response_run"],))
            if response["status"] in ("running", "finished"):
                store.write("UPDATE lead_questions SET status='answered' WHERE id=?", (item["id"],))
                if item["inbox_id"]:
                    store.write("UPDATE inbox SET closed=? WHERE id=?", (time.time(), item["inbox_id"]))
            elif item["status"] == "answering":
                store.write("UPDATE lead_questions SET status='awaiting_user',response_run=NULL WHERE id=?", (item["id"],))
            else:
                escalate_question(store, item, "The agent reply was interrupted. Please resolve: " + item["question"])
        elif item["status"] == "answering":
            store.write("UPDATE lead_questions SET status='awaiting_user' WHERE id=?", (item["id"],))
        else:
            runs = store.rows("SELECT status FROM runs WHERE kind=? ORDER BY started DESC LIMIT 1", ("mediate:" + item["id"],))
            if not runs:
                escalate_question(store, item, "Lead handoff was interrupted before it started. Please resolve: " + item["question"])
            elif runs[0]["status"] != "running":
                escalate_question(store, item, "Lead mediation was interrupted. Please resolve: " + item["question"])


def read_account_limits(timeout: float = 10) -> list[dict]:
    """Read authenticated Codex quotas without starting a thread or model turn."""
    import selectors

    proc = subprocess.Popen(["codex", "app-server", "--stdio"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    selector = selectors.DefaultSelector()
    try:
        selector.register(proc.stdout, selectors.EVENT_READ)

        def send(message):
            proc.stdin.write((json.dumps(message) + "\n").encode())
            proc.stdin.flush()

        send({"id": 0, "method": "initialize", "params": {
            "clientInfo": {"name": "agent_orchestrator", "version": "0.1.0"}}})
        deadline, buffer = time.monotonic() + timeout, b""
        while time.monotonic() < deadline:
            if not selector.select(max(0, deadline - time.monotonic())):
                break
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                raise ValueError("Codex limits service closed before responding")
            buffer += chunk
            if len(buffer) > 1_000_000:
                raise ValueError("Codex limits response exceeded its size limit")
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(message, dict) or message.get("id") not in (0, 1):
                    continue
                if "error" in message:
                    raise ValueError("Codex account limits are unavailable")
                if message["id"] == 0:
                    send({"method": "initialized", "params": {}})
                    send({"id": 1, "method": "account/rateLimits/read",
                          "params": {"excludeResetCreditDetails": True}})
                elif isinstance(message.get("result"), dict):
                    return account_limit_windows(message["result"])
        raise ValueError("Codex account limits timed out")
    finally:
        selector.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        proc.stdin.close()
        proc.stdout.close()


def account_limit_windows(result: dict) -> list[dict]:
    """Keep only quota display fields; account identifiers never enter the UI."""
    buckets = result.get("rateLimitsByLimitId")
    if not isinstance(buckets, dict) or not buckets:
        buckets = {"codex": result.get("rateLimits")}
    windows = []
    for key, bucket in buckets.items():
        if not isinstance(bucket, dict):
            continue
        for kind in ("primary", "secondary"):
            window = bucket.get(kind)
            if not isinstance(window, dict):
                continue
            used = window.get("usedPercent")
            if type(used) is not int or used < 0:
                continue
            minutes, reset = window.get("windowDurationMins"), window.get("resetsAt")
            name = bucket.get("limitName") or bucket.get("limitId") or key
            windows.append({"name": str(name)[:100], "used_percent": used,
                            "remaining_percent": max(0, 100 - used),
                            "window_minutes": minutes if type(minutes) is int and minutes > 0 else None,
                            "resets_at": reset if type(reset) is int and reset > 0 else None})
    return windows


_limits_lock = threading.Lock()
_limits_cache = {"status": "loading", "windows": [], "updated_at": None}
_limits_refreshing = False
_limits_attempted = None


def account_limits() -> dict:
    """Return immediately; refresh account quotas at most once a minute per process."""
    global _limits_refreshing, _limits_attempted
    with _limits_lock:
        if not _limits_refreshing and (_limits_attempted is None or time.monotonic() - _limits_attempted >= 60):
            _limits_refreshing = True
            _limits_attempted = time.monotonic()
            threading.Thread(target=_refresh_account_limits, daemon=True).start()
        return {**_limits_cache, "windows": [dict(window) for window in _limits_cache["windows"]]}


def _refresh_account_limits() -> None:
    global _limits_refreshing
    try:
        windows = read_account_limits()
        value = {"status": "ready" if windows else "unavailable", "windows": windows,
                 "updated_at": time.time()}
    except (OSError, ValueError, subprocess.SubprocessError):
        value = None
    with _limits_lock:
        if value is not None:
            _limits_cache.update(value)
        else:
            _limits_cache["status"] = "stale" if _limits_cache["windows"] else "unavailable"
        _limits_refreshing = False
