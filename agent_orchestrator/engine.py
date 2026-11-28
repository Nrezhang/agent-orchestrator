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
from contextlib import nullcontext
from pathlib import Path

from .attachments import transcript
from . import skills
from .inbox import require_task_action
from .store import Store, dumps, uid, locked

MAX_LEAD_ROUNDS = 6
MAX_QUESTION_ROUNDS = 3
PLAN = """You are the engineering lead in Agent Orchestrator. Understand the user's intent.
Read project instructions and inspect the code. Answer explanation/inspection questions
with {"summary":"your answer", "tasks":[]}; no specialty skill is needed for answers.
For implementation, break the request into independent tasks. Own architecture
and shared API/data contracts in the plan, and include those contracts in every task prompt.
Choose meaningful specialist task titles, e.g. UI: voice capture, Backend: transcription.
Every task MUST include expected_files with the relative files or directory prefixes it will change, and use a real installed skill. Role labels are not skill assignments.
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
Return ONLY JSON: {"verdict":"pass" or "fail" or "blocked", "findings":["blocking code defects"], "notes":["informational details"], "verification":"available or unavailable"}.
Use pass only when the scope is met and no blocking findings remain. An inability to
repeat a check in your read-only sandbox is a verification limitation, not a code defect.
Use the operator's matching check record below as test evidence. Independently inspect
the diff and acceptance criteria. Use blocked if required evidence is missing or insufficient;
explain why in notes. Never put informational details in findings.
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


class QueuedLaunchError(OSError):
    """The failed launch and its retry action are already recorded."""


def start(store: Store, chat_id: str, prompt: str, kind: str = "chat", question_id: str | None = None, decision_answer: str | None = None, queued_id: int | None = None, attachments=(), *, inbox_id=None, inbox_revision=None, retry_key=None, triage_task=None) -> str:
    """Reserve the run transactionally before creating a detached runner."""
    chat = store.chat(chat_id)
    requested_kind = kind
    if chat["role"] == "lead" and not has_commit(chat["cwd"]):
        if kind == "plan":
            raise ValueError("Feature planning requires a Git repository with a commit; send a plain message to inspect or create a project first.")
        kind = "workspace"
    path = "" if kind == "workspace" or chat["role"] == "lead" else skills.resolve(chat["skill"])
    run, now = uid("r-"), time.time()
    try:
        store.db.execute("BEGIN IMMEDIATE")
        with store.db:
            if inbox_id is not None:
                require_task_action(store, inbox_id, kind.removeprefix('review:'), 'review', inbox_revision)
            if queued_id is not None:
                queued = store.db.execute("SELECT * FROM lead_queue WHERE id=? AND chat=? AND prompt=? AND kind=? AND failure IS NULL",
                                          (queued_id, chat_id, prompt, requested_kind)).fetchone()
                if queued is None:
                    raise ValueError("Queued message already consumed")
                from .lead_chat import claim_decision
                recovery_key = 'queue:' + str(queued_id)
                if store.rows("SELECT key FROM workflow_retries WHERE key=? AND status='running'", (recovery_key,)):
                    retry_key = recovery_key
                question_id = queued["question_id"]
                claim_decision(store, queued["decision_id"], chat_id, queued_id, question_id)
                attachments = json.loads(queued["attachments"])
                store.db.execute("DELETE FROM lead_queue WHERE id=?", (queued_id,))
            if not prompt.strip() and not attachments:
                raise ValueError("A message is required")
            if chat["role"] in ("worker", "reviewer"):
                worker = chat_id if chat["role"] == "worker" else chat["parent"]
                busy = store.rows("""SELECT f.id FROM features f JOIN tasks t ON t.feature=f.id OR t.id=f.integration_task
                    WHERE t.chat=? AND f.status IN ('integrating','publishing','drafting')""", (worker,))
                if busy:
                    raise ValueError("Wait for feature integration or publication to finish")
                if worker and store.rows("""SELECT r.id FROM runs r JOIN chats c ON c.id=r.chat
                        WHERE r.status='running' AND c.id!=? AND (c.id=? OR c.parent=?)""",
                        (chat_id, worker, worker)):
                    raise ValueError("Wait for the active worker or reviewer of this task")
            if kind.startswith("mediate:"):
                claimed = store.db.execute("UPDATE lead_questions SET status='routing' WHERE id=? AND status='pending'", (kind.split(":", 1)[1],)).rowcount
                if not claimed:
                    raise ValueError("Question mediation is already being handled")
            store.db.execute("INSERT INTO runs(id,chat,prompt,kind,status,started,attachments,pending_submission,retry_key,triage_task) VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (run, chat_id, prompt, kind, "running", now, dumps(attachments),
                              dumps(dict(queued)) if queued_id is not None else None, retry_key, triage_task))
            if question_id:
                claimed = store.db.execute("UPDATE lead_questions SET response_run=?,status=CASE WHEN status='awaiting_user' THEN 'answering' ELSE status END WHERE id=? AND worker=? AND status IN ('routing','answering','awaiting_user') AND response_run IS NULL", (run, question_id, chat_id)).rowcount
                if not claimed:
                    raise ValueError("Question reply is already being handled")
                if decision_answer is not None:
                    store.db.execute("UPDATE inbox SET answer=? WHERE id=(SELECT inbox_id FROM lead_questions WHERE id=?)", (decision_answer, question_id))
            store.db.execute("UPDATE chats SET status='running',skill_path=?,updated=? WHERE id=?",
                             (str(path), now, chat_id))
            if chat["role"] == "worker":
                store.db.execute("UPDATE tasks SET status='running',updated=? WHERE chat=?", (now, chat_id))
                store.db.execute("""UPDATE features SET status='building',error='',updated=? WHERE status='blocked'
                    AND id=(SELECT feature FROM tasks WHERE chat=?)""", (now, chat_id))
                store.db.execute("UPDATE automatic_reviews SET attempted=0 WHERE task IN (SELECT id FROM tasks WHERE chat=?)", (chat_id,))
    except sqlite3.IntegrityError as exc:
        raise ValueError("This chat already has a running turn") from exc
    store.message(chat_id, "desk" if kind.startswith("mediate:") else "you",
                  "Considering a worker question…" if kind.startswith("mediate:") else transcript(prompt, attachments))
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
    except OSError as exc:
        with store.db:
            store.db.execute("UPDATE runs SET status='failed',ended=? WHERE id=?", (time.time(), run))
            store.db.execute("UPDATE chats SET status='failed' WHERE id=?", (chat_id,))
            store.db.execute("UPDATE tasks SET status='blocked' WHERE chat=?", (chat_id,))
            if queued_id is not None:
                from .lead_chat import restore_submission
                restore_submission(store, run, exc)
        if question_id:
            recover_questions(store)
        if queued_id is not None:
            raise QueuedLaunchError(str(exc)) from exc
        raise
    store.write("UPDATE runs SET pid=? WHERE id=?", (proc.pid, run))
    threading.Thread(target=proc.wait, daemon=True).start()
    return run


def dispatch(store: Store, task_id: str) -> str:
    """Isolate every worker's writes on its own branch."""
    task = store.task(task_id)
    if task["status"] not in ("planned", "queued"):
        raise ValueError("Task has already been dispatched or blocked; resume its worker chat instead")
    proj = store.one("SELECT * FROM projects WHERE id=?", (task["project"],))
    if not has_commit(proj["path"]):
        raise ValueError("Feature workers require a Git repository with at least one commit. Use the lead chat to create a project first.")
    from .planning import task_ready
    if not task_ready(store, task):
        raise ValueError('Waiting for an earlier task that changes the same files')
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
        if task['feature'] and task['expected_files'] != '[]':
            from .planning import overlaps
            predecessors = store.rows("""SELECT * FROM tasks WHERE feature=? AND rowid<
                (SELECT rowid FROM tasks WHERE id=?) ORDER BY rowid""", (task['feature'], task_id))
            for predecessor in predecessors:
                if overlaps(json.loads(task['expected_files']), json.loads(predecessor['expected_files'])):
                    if not certify(store, predecessor['id']):
                        raise ValueError('Earlier overlapping task needs current verification')
                    earlier = store.chat(predecessor['chat'])
                    if git(earlier['cwd'], 'status', '--porcelain'):
                        raise ValueError('Earlier overlapping task has uncommitted changes')
                    git(cwd, 'merge', '--no-edit', '--no-ff', git(earlier['cwd'], 'rev-parse', 'HEAD'))
            base = git(cwd, 'rev-parse', 'HEAD')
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


def certify(store: Store, task_id: str, *, revalidate: bool = False) -> bool:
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
    if valid and not revalidate:
        # Rechecking valid evidence must not defeat concurrent stale-evidence invalidation.
        store.write("UPDATE tasks SET status='verified',updated=? WHERE id=? AND updated=? AND status!='verified'",
                    (time.time(), task_id, task['updated']))
        store.write("UPDATE inbox SET closed=? WHERE chat=? AND question LIKE 'Review required:%'",
                    (time.time(), task["chat"]))
    elif not valid and task["status"] == "verified":
        store.write("UPDATE tasks SET status='needs_review',updated=? WHERE id=? AND updated=? AND status='verified'",
                    (time.time(), task_id, task["updated"]))
    return valid


def operator_verify(store: Store, task_id: str, argv: list[str], *, inbox_id=None, inbox_revision=None) -> int:
    """Serialize an operator's check with integration and publication of that feature."""
    from . import features
    owner = store.rows("""SELECT f.id FROM features f JOIN tasks t ON t.feature=f.id OR t.id=f.integration_task
                          WHERE t.id=?""", (task_id,))
    if owner or inbox_id is not None:
        with features.locked(store, owner[0]["id"] if owner else task_id) as acquired:
            if not acquired:
                raise ValueError("Wait for feature integration or publication before running a check")
            return verify(store, task_id, argv, inbox_id=inbox_id, inbox_revision=inbox_revision)
    return verify(store, task_id, argv)


def verify(store: Store, task_id: str, argv: list[str], timeout: int = 300, *, inbox_id=None, inbox_revision=None, reuse=False) -> int:
    task = store.task(task_id)
    if not task["chat"] or not argv:
        raise ValueError("Dispatch a task, then supply a check command")
    chat = store.chat(task["chat"])
    if chat["status"] == "running":
        raise ValueError("Wait for the worker before verifying")
    # Automatic completion callbacks share a lock and reuse only matching passing evidence.
    with locked(store, 'automatic-check:' + task_id, wait=True) if reuse else nullcontext(True):
        with store.checking(chat["id"]):
            if inbox_id is not None:
                with store.db:
                    store.db.execute('BEGIN IMMEDIATE')
                    inbox_revision = require_task_action(store, inbox_id, task_id, 'check', inbox_revision)
            before = fingerprint(chat["cwd"])
            if reuse:
                previous = store.rows('SELECT * FROM checks WHERE task=? ORDER BY id DESC LIMIT 1', (task_id,))
                if previous and previous[0]['exit_code'] == 0 and json.loads(previous[0]['command']) == argv and (
                        previous[0]['revision'], previous[0]['fingerprint']) == before:
                    return 0
            try:
                proc = subprocess.run(argv, cwd=chat["cwd"], stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, timeout=timeout)
                rc, output = proc.returncode, proc.stdout
            except subprocess.TimeoutExpired:
                rc, output = 124, "Verification timed out"
            after = fingerprint(chat["cwd"])
            if before != after:
                rc, output = 125, output + "\nCheck changed the source tree; rerun against stable code."
            with store.db:
                if inbox_id is not None:
                    # Certification or dismissal may finish while the check is running.
                    store.db.execute('BEGIN IMMEDIATE')
                    require_task_action(store, inbox_id, task_id, 'check', inbox_revision)
                store.db.execute("""INSERT INTO checks(task,command,exit_code,output,revision,fingerprint,ts)
                    VALUES(?,?,?,?,?,?,?)""", (task_id, dumps(argv), rc, output[-100000:], *after, time.time()))
            store.message(chat["id"], "check", f"exit {rc}: {dumps(argv)}\n{output[-12000:]}")
            certify(store, task_id)
            return rc


def review(store: Store, task_id: str, skill: str, *, inbox_id=None, inbox_revision=None) -> str:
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
        return start(store, id_, prompt, "review:" + task_id, inbox_id=inbox_id, inbox_revision=inbox_revision)
    except ValueError:
        if not store.rows("SELECT id FROM runs WHERE chat=?", (id_,)):
            store.write("DELETE FROM chats WHERE id=?", (id_,))
        raise


def review_evidence(store, task_id):
    task = store.task(task_id)
    try:
        head, source = fingerprint(store.chat(task['chat'])['cwd'])
    except (OSError, ValueError):
        return '\nOperator verification evidence is unavailable for the current worktree.\n'
    checks = store.rows('SELECT * FROM checks WHERE task=? ORDER BY id DESC LIMIT 1', (task_id,))
    evidence = {'revision': head, 'fingerprint': source, 'interpreter': sys.executable}
    if checks and (checks[0]['revision'], checks[0]['fingerprint']) == (head, source):
        evidence['check'] = {key: checks[0][key] for key in ('command', 'exit_code', 'output')}
    else:
        evidence['check'] = None
    return '\nOperator-recorded verification evidence for the current source tree:\n' + dumps(evidence) + '\n'


def review_result(obj):
    if obj.get('verdict') not in ('pass', 'fail', 'blocked') or not isinstance(obj.get('findings'), list):
        raise ValueError('Reviewer returned an invalid verdict')
    findings = []
    for item in obj['findings']:
        if isinstance(item, str):
            findings.append(item)
        elif isinstance(item, dict) and item.get('severity') in ('info', 'optional'):
            continue
        elif isinstance(item, dict) and isinstance(item.get('message'), str):
            findings.append(item['message'])
        else:
            raise ValueError('Reviewer returned an invalid finding')
    if obj['verdict'] == 'blocked' or (not findings and obj.get('verification') == 'unavailable'):
        return 'blocked', []
    return ('fail' if findings else obj['verdict']), findings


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


def codex_argv(chat: dict, workspace: bool = False, policy: dict | None = None, images=()) -> list[str]:
    sandbox = "workspace-write" if chat["role"] == "worker" else "read-only"
    argv = ["codex", "-c", f'sandbox_mode="{sandbox}"', "-c", 'approval_policy="never"', "-c", "features.multi_agent=false", "-c", "features.multi_agent_v2=false"]
    for key, value in (policy or {}).items():
        argv += ["-c", ("model_reasoning_effort" if key == "reasoning_effort" else key) + "=" + json.dumps(value)]
    argv += ["exec"]
    if chat["thread"]:
        argv += ["resume", chat["thread"]]
    for image in images:
        argv += ["--image", str(image)]
    return argv + (["--skip-git-repo-check"] if workspace else []) + ["--json", "-"]


def event_text(item: dict) -> str:
    kind = item.get("type", "event")
    if kind == "command_execution":
        text = f"$ {item.get('command', '')}\n{item.get('aggregated_output', '')}"[-16000:]
        code = item.get("exit_code")
        if code is not None:
            text += f"\n{'Passed' if code == 0 else 'Failed'} (exit {code})"
        if item.get("status"):
            text += f"\nStatus: {item['status']}"
        return text
    if kind in ("file_change", "mcp_tool_call"):
        if kind == "file_change":
            text = "Changes: " + dumps(item.get("changes", []))
        else:
            text = f"MCP tool: {item.get('server', '')}/{item.get('tool', '')}"
        if item.get("status"):
            text += f"\nStatus: {item['status']}"
        if item.get("error"):
            error = item["error"]
            text += "\nError: " + (error if isinstance(error, str) else dumps(error))
        return text
    return str(item.get("text") or item.get("message") or kind)[:1_000_000]


def run(store: Store, run_id: str) -> None:
    """Detached runner survives a closed console and persists every visible event."""
    with store.db:
        if not store.db.execute("UPDATE runs SET pid=? WHERE id=? AND status='running'", (os.getpid(), run_id)).rowcount:
            return
    job = store.one("SELECT * FROM runs WHERE id=?", (run_id,))
    chat = store.chat(job["chat"])
    from . import lead_actions, lead_chat, planning
    worker_done, failed_review = None, None
    code, completed, final, proc = 1, False, "", None
    review_before = None
    try:
        if job['kind'].startswith('review:'):
            review_before = fingerprint(chat['cwd'])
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
        if job['kind'].startswith('review:'):
            prefix += review_evidence(store, job['kind'].split(':', 1)[1])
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
        images = [store.root / ref["path"] for ref in json.loads(job["attachments"])]
        for round_number in range(MAX_LEAD_ROUNDS):
            completed, final = False, ""
            chat = store.chat(chat["id"])
            with (store.root / "logs" / f"{run_id}.stderr").open("a") as stderr:
                proc = subprocess.Popen(codex_argv(chat, job["kind"] == "workspace", policy, images if round_number == 0 else ()), cwd=chat["cwd"], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=stderr, text=True, env=env, start_new_session=True)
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
                    if job['pending_submission'] and kind in ('turn.started', 'item.started', 'item.completed', 'turn.completed', 'turn.failed'):
                        submission = json.loads(job['pending_submission'])
                        with store.db:
                            if not store.db.execute("""UPDATE runs SET pending_submission=NULL WHERE id=?
                                    AND status='running' AND pending_submission IS NOT NULL""", (run_id,)).rowcount:
                                return
                            lead_chat.close_decision(store, submission)
                            if submission.get('question_id'):
                                store.db.execute("UPDATE lead_questions SET status='answered' WHERE id=? AND response_run=?",
                                                 (submission['question_id'], run_id))
                            if job.get('retry_key'):
                                store.db.execute("UPDATE workflow_retries SET status='done' WHERE key=?", (job['retry_key'],))
                        job['pending_submission'] = None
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
            if job.get('triage_task') and (obj.get('tasks') or obj.get('features')):
                raise ValueError('Stalled-task triage must operate on existing work or report a concrete blocker')
            if job.get('triage_task') and isinstance(obj.get('operation'), dict):
                if obj['operation'].get('task') not in (None, job['triage_task']):
                    raise ValueError('Triage must operate on the original stalled task')
                obj['operation']['task'] = job['triage_task']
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
                verdict, findings = review_result(obj)
                after = fingerprint(chat["cwd"])
                if after != review_before:
                    verdict, findings = 'blocked', []
                store.write("""INSERT INTO reviews(task,chat,verdict,revision,fingerprint,ts)
                    VALUES(?,?,?,?,?,?)""", (task_id, chat["id"], verdict, *after, time.time()))
                certify(store, task_id)
                if verdict == 'blocked':
                    from . import recovery
                    recovery.schedule_review(store, chat, task_id, str(obj.get('notes') or obj.get('findings') or 'Source changed or verification unavailable'))
                if verdict == "fail":
                    failed_review = (task_id, findings or ["Reviewer did not pass the current revision"])
                    store.question(chat["id"], "QA found issues: " + "; ".join(str(finding) for finding in obj["findings"]) + ". Resume the worker with corrections, then request a new review.", task_id=task_id, findings=obj["findings"])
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
        from . import recovery
        recovery.complete(store, chat['id'], job['kind'])
        status = "idle" if chat["role"] == "lead" else "finished"
        store.write("UPDATE chats SET status=?,updated=? WHERE id=?", (status, time.time(), chat["id"]))
        store.write("UPDATE runs SET status='finished',ended=?,exit_code=? WHERE id=?", (time.time(), code, run_id))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        store.message(chat["id"], "error", str(exc))
        if job['kind'].startswith('review:'):
            from . import recovery
            recovery.schedule_review(store, chat, job['kind'].split(':', 1)[1], str(exc))
        if job["kind"].startswith("mediate:"):
            item = store.one("SELECT * FROM lead_questions WHERE id=?", (job["kind"].split(":", 1)[1],))
            if item["status"] == "routing":
                escalate_question(store, item, f"Lead could not resolve this question: {exc}\n{item['question']}")
        with store.db:
            store.db.execute("UPDATE runs SET status='failed',ended=?,exit_code=? WHERE id=?", (time.time(), code, run_id))
            store.db.execute("UPDATE chats SET status='failed',updated=? WHERE id=?", (time.time(), chat["id"]))
            store.db.execute("UPDATE tasks SET status='blocked' WHERE chat=?", (chat["id"],))
            restored = lead_chat.restore_submission(store, run_id, exc)
            if not restored and not job["kind"].startswith("mediate:"):
                store.db.execute('INSERT INTO inbox(chat,question,created) VALUES(?,?,?)',
                                 (chat["id"], f"Run failed: {exc}", time.time()))
        if not job['kind'].startswith(('review:', 'mediate:')):
            from . import recovery
            recovery.schedule_run(store, chat, job, str(exc))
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
                    try:
                        stream.close()
                    except BrokenPipeError:
                        pass
        try:
            if worker_done:
                lead_actions.after_worker(store, worker_done)
            if failed_review:
                lead_actions.after_review(store, *failed_review)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            store.question(chat["id"], f"Workflow follow-up needs attention: {exc}")
        pump(store)
        from . import recovery
        if recovery.delivery_pending(store):
            recovery.wake(store)


def enqueue(store: Store, project_id: str) -> int:
    """Queue independent tasks; detached runners keep the queue moving."""
    store.write("UPDATE tasks SET status='queued' WHERE project=? AND status='planned'", (project_id,))
    return pump(store)


def pump(store: Store) -> int:
    from . import features, lead_chat
    from . import recovery
    recovery.sweep(store)
    recovery.pump(store)
    lead_chat.pump(store)
    pump_questions(store)
    pump_reviews(store)
    for item in store.rows("SELECT id FROM features WHERE status IN ('building','reviewing','waiting')"):
        features.advance(store, item["id"])
    started = 0
    for task in store.rows("SELECT t.* FROM tasks t LEFT JOIN features f ON t.feature=f.id WHERE t.status='queued' AND (f.id IS NULL OR f.status='building') ORDER BY t.created"):
        from .planning import task_ready
        if not task_ready(store, task):
            continue
        try:
            dispatch(store, task["id"])
            started += 1
        except (ValueError, OSError) as exc:
            if "already been dispatched" in str(exc):
                continue
            store.write("UPDATE tasks SET status='blocked' WHERE id=?", (task["id"],))
            lead = store.one("SELECT * FROM chats WHERE project=? AND role='lead'", (task["project"],))
            store.question(lead["id"], f"Could not dispatch {task['id']}: {exc}", task_id=task["id"])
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


def recover(store: Store, *, wake=True) -> int:
    """Mark interrupted runners without signalling possibly recycled process IDs."""
    from . import lead_chat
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
            if not store.db.execute("UPDATE runs SET status='interrupted',ended=? WHERE id=? AND status='running'",
                                    (time.time(), run_["id"])).rowcount:
                continue
            store.db.execute("UPDATE chats SET status='interrupted' WHERE id=?", (run_["chat"],))
            store.db.execute("UPDATE tasks SET status='blocked' WHERE chat=?", (run_["chat"],))
            restored = lead_chat.restore_submission(store, run_["id"], 'Runner interrupted before Codex confirmed receipt; check the original chat before retrying')
        if run_["kind"].startswith("mediate:"):
            item = store.one("SELECT * FROM lead_questions WHERE id=?", (run_["kind"].split(":", 1)[1],))
            if item["status"] == "routing" and not item["response_run"]:
                escalate_question(store, item, "Lead was interrupted while considering: " + item["question"])
        elif run_['kind'].startswith('review:'):
            from . import recovery
            recovery.schedule_review(store, store.chat(run_['chat']), run_['kind'].split(':', 1)[1], 'Reviewer runner was interrupted')
        elif not restored:
            store.question(run_["chat"], "Runner was interrupted. Inspect the worker tree and resume this chat.")
        count += 1
    recover_questions(store)
    lead_chat.pump(store)
    from . import recovery
    recovery.recover(store)
    recovery.sweep(store)
    if wake and recovery.delivery_pending(store):
        recovery.wake(store)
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
    from . import lead_actions
    for item in store.rows("SELECT a.*, t.chat FROM automatic_reviews a JOIN tasks t ON t.id=a.task JOIN chats c ON c.id=t.chat WHERE a.attempted=0 AND t.status='needs_review' AND c.status != 'running'"):
        with store.db:
            claimed = store.db.execute("UPDATE automatic_reviews SET attempted=1 WHERE task=? AND attempted=0", (item["task"],)).rowcount
        if not claimed:
            continue
        try:
            task = store.task(item['task'])
            if task['feature']:
                check = store.rows('SELECT revision,fingerprint,exit_code FROM checks WHERE task=? ORDER BY id DESC LIMIT 1', (task['id'],))
                current = fingerprint(store.chat(task['chat'])['cwd'])
                if not check or check[0]['exit_code'] or (check[0]['revision'], check[0]['fingerprint']) != current:
                    lead_actions.after_worker(store, task['id'])
                    if store.task(task['id'])['status'] != 'needs_review':
                        continue
            review(store, item["task"], item["skill"])
        except (ValueError, OSError) as exc:
            if any(message in str(exc) for message in (
                    'Wait for the worker', 'Wait for the active worker or reviewer',
                    'Wait for feature integration or publication')):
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


def answer_worker_decision(store: Store, question_id: str, answer: str, attachments=()) -> str:
    item = store.one("SELECT * FROM lead_questions WHERE id=?", (question_id,))
    if item["status"] != "awaiting_user":
        raise ValueError("This decision is no longer awaiting an answer")
    decision = store.one("SELECT question FROM inbox WHERE id=?", (item["inbox_id"],))["question"]
    resume_question_agent(store, item, "Original question: " + item["question"] + "\nUser decision for: " + decision + "\n" + answer, decision_answer=answer, attachments=attachments)
    store.message(item["lead"], "you", transcript(answer, attachments))
    return "Decision sent to the worker."


def queue_question(store: Store, chat: dict, question: str) -> None:
    lead = store.one("SELECT id FROM chats WHERE project=? AND role='lead'", (chat["project"],))
    store.write("INSERT INTO lead_questions(id,worker,lead,question,created) VALUES(?,?,?,?,?)",
                (uid("q-"), chat["id"], lead["id"], question[:4000], time.time()))


def resume_question_agent(store: Store, item: dict, prompt: str, decision_answer: str | None = None, attachments=()) -> str:
    source = store.chat(item["worker"])
    kind = "chat"
    if source["role"] == "reviewer":
        task = store.one("SELECT id FROM tasks WHERE chat=?", (source["parent"],))
        kind = "review:" + task["id"]
    if decision_answer is not None:
        from . import lead_chat
        queued = lead_chat.enqueue(store, source['id'], prompt, kind, attachments, item['inbox_id'], decision_answer, item['id'], item['lead'])
        return lead_chat.deliver(store, queued)
    return start(store, source["id"], prompt, kind, question_id=item["id"], attachments=attachments)


def finish_question(store: Store, item: dict, answer: str | None = None) -> None:
    with store.db:
        store.db.execute("UPDATE lead_questions SET status='answered' WHERE id=?", (item["id"],))
        if item["inbox_id"] is not None:
            store.db.execute("UPDATE inbox SET answer=COALESCE(?,answer),closed=COALESCE(closed,?) WHERE id=?",
                             (answer, time.time(), item["inbox_id"]))


def recover_questions(store: Store) -> None:
    # Repair decisions left open by older versions after the response was delivered.
    store.write("""UPDATE inbox SET closed=? WHERE closed IS NULL AND id IN
                   (SELECT inbox_id FROM lead_questions WHERE status='answered')""", (time.time(),))
    for item in store.rows("SELECT * FROM lead_questions WHERE status IN ('routing','answering')"):
        if item["response_run"]:
            response = store.one("SELECT status,pending_submission FROM runs WHERE id=?", (item["response_run"],))
            if response["pending_submission"]:
                continue
            if response["status"] in ("running", "finished"):
                finish_question(store, item)
            elif item["status"] == "answering":
                store.write("UPDATE lead_questions SET status='awaiting_user',response_run=NULL WHERE id=? AND response_run=? AND status='answering'", (item["id"], item["response_run"]))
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
