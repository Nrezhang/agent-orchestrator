"""SQLite ledger shared by the console, detached runners and local dashboard."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


def pr_url(value):
    """GitHub PR identity shared by ledger joins, /link, and gh lookups."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"https://github\.com/([a-z0-9_.-]+/[a-z0-9_.-]+)/pull/0*([1-9][0-9]*)/*(?:[?#].*)?",
                         value, re.IGNORECASE | re.ASCII)
    if match:
        return f"https://github.com/{match[1].lower()}/pull/{match[2]}"


def data_dir() -> Path:
    """Resolve global state independently of the current project."""
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return Path(os.environ.get("AGENT_ORCHESTRATOR_HOME") or base / "agent-orchestrator")


@contextmanager
def locked(store, key, wait=False, remove_on_release=False):
    import fcntl
    directory = store.root / "locks"
    directory.mkdir(exist_ok=True)
    # IDs come from the ledger; hash them before using them as filenames.
    import hashlib
    path = directory / (hashlib.sha256(key.encode()).hexdigest() + ".lock")
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            if remove_on_release:
                path.unlink(missing_ok=True)
            fcntl.flock(handle, fcntl.LOCK_UN)


class Store:
    """Small transactional repository; each process owns its connection."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or data_dir()).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(self.root / "orchestrator.sqlite3", timeout=20)
        self.db.create_function("pr_url", 1, pr_url, deterministic=True)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL, name TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chats (
                id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
                parent TEXT REFERENCES chats(id), name TEXT NOT NULL, role TEXT NOT NULL,
                skill TEXT NOT NULL, skill_path TEXT NOT NULL, cwd TEXT NOT NULL,
                branch TEXT, thread TEXT, status TEXT NOT NULL DEFAULT 'idle',
                created REAL NOT NULL, updated REAL NOT NULL);
            CREATE UNIQUE INDEX IF NOT EXISTS one_lead ON chats(project) WHERE role='lead';
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY, chat TEXT NOT NULL REFERENCES chats(id),
                role TEXT NOT NULL, text TEXT NOT NULL, ts REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS lead_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat TEXT NOT NULL REFERENCES chats(id),
                prompt TEXT NOT NULL, kind TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS features (
                id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id), title TEXT NOT NULL,
                prompt TEXT NOT NULL, base TEXT NOT NULL, target_branch TEXT NOT NULL, branch TEXT NOT NULL,
                review_skill TEXT NOT NULL, check_command TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'building', integration_task TEXT, depends_on TEXT REFERENCES features(id),
                pr TEXT, input_revision TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '',
                created REAL NOT NULL, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS feature_dependencies (
                feature TEXT NOT NULL REFERENCES features(id), prerequisite TEXT NOT NULL REFERENCES features(id),
                PRIMARY KEY(feature,prerequisite));
            CREATE TABLE IF NOT EXISTS pull_requests (
                url TEXT PRIMARY KEY, state TEXT, merge_commit TEXT, attempted REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id),
                chat TEXT REFERENCES chats(id), title TEXT NOT NULL, prompt TEXT NOT NULL,
                skill TEXT NOT NULL, skill_path TEXT NOT NULL,
                definition_of_done TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'planned', branch TEXT, base TEXT, pr TEXT,
                created REAL NOT NULL, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS lead_questions (
                id TEXT PRIMARY KEY, worker TEXT NOT NULL REFERENCES chats(id),
                lead TEXT NOT NULL REFERENCES chats(id), question TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', inbox_id INTEGER REFERENCES inbox(id), response_run TEXT,
                created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS automatic_reviews (
                task TEXT PRIMARY KEY REFERENCES tasks(id), skill TEXT NOT NULL,
                attempted INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, chat TEXT NOT NULL REFERENCES chats(id),
                prompt TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL,
                pid INTEGER, started REAL NOT NULL, ended REAL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                cached_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0, cost REAL, exit_code INTEGER);
            CREATE UNIQUE INDEX IF NOT EXISTS one_run ON runs(chat) WHERE status='running';
            CREATE TABLE IF NOT EXISTS inbox (
                id INTEGER PRIMARY KEY, chat TEXT NOT NULL REFERENCES chats(id),
                question TEXT NOT NULL, answer TEXT, created REAL NOT NULL, closed REAL);
            CREATE TABLE IF NOT EXISTS feature_split_decisions (
                inbox_id INTEGER PRIMARY KEY REFERENCES inbox(id), run TEXT NOT NULL REFERENCES runs(id),
                plan TEXT NOT NULL, target_branch TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS workflow_retries (
                key TEXT PRIMARY KEY, chat TEXT NOT NULL REFERENCES chats(id), kind TEXT NOT NULL,
                prompt TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', error TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS active_checks (
                id TEXT PRIMARY KEY, chat TEXT NOT NULL REFERENCES chats(id), pid INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS checks (
                id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id),
                command TEXT NOT NULL, exit_code INTEGER NOT NULL, output TEXT NOT NULL,
                revision TEXT NOT NULL, fingerprint TEXT NOT NULL, ts REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id),
                chat TEXT NOT NULL REFERENCES chats(id), verdict TEXT NOT NULL,
                revision TEXT NOT NULL, fingerprint TEXT NOT NULL, ts REAL NOT NULL);
        """)

        columns = {
            "runs": {"triage_task": "TEXT REFERENCES tasks(id)", "retry_key": "TEXT", "attachments": "TEXT NOT NULL DEFAULT '[]'", "pending_submission": "TEXT"},
            "lead_queue": {"attachments": "TEXT NOT NULL DEFAULT '[]'", "failure": "TEXT",
                           "decision_id": "INTEGER REFERENCES inbox(id)", "decision_answer": "TEXT", "question_id": "TEXT REFERENCES lead_questions(id)",
                           "origin_chat": "TEXT REFERENCES chats(id)"},
            "lead_questions": {"response_run": "TEXT"},
            "chats": {"display_after": "INTEGER NOT NULL DEFAULT 0", "context_after": "INTEGER NOT NULL DEFAULT 0"},
            "workflow_retries": {"triage_task": "TEXT REFERENCES tasks(id)", "attachments": "TEXT NOT NULL DEFAULT '[]'"},
            "features": {"draft_attempted": "REAL NOT NULL DEFAULT 0"},
            "tasks": {"expected_files": "TEXT NOT NULL DEFAULT '[]'", "definition_of_done": "TEXT NOT NULL DEFAULT ''", "feature": "TEXT REFERENCES features(id)",
                      "repair_attempts": "INTEGER NOT NULL DEFAULT 0"},
            "inbox": {"retry_queue": "INTEGER", "answer_queue": "INTEGER", "task_id": "TEXT REFERENCES tasks(id)", "findings": "TEXT", "category": "TEXT NOT NULL DEFAULT 'notice'", "options": "TEXT NOT NULL DEFAULT '[]'"},
        }
        for table, definitions in columns.items():
            existing = {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}
            if not definitions.keys() <= existing:
                self.db.execute("BEGIN IMMEDIATE")
                with self.db:
                    existing = {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}
                    for name in definitions.keys() - existing:
                        self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definitions[name]}")

        if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
            self.db.execute("BEGIN IMMEDIATE")
            with self.db:
                # Older monitors could cache the same PR under several case variants.
                for row in self.rows("SELECT DISTINCT pr_url(url) key FROM pull_requests WHERE url!=pr_url(url)"):
                    key = row["key"]
                    cached = self.one("""SELECT state,merge_commit,MAX(attempted) OVER () attempted_at
                        FROM pull_requests WHERE pr_url(url)=?
                        ORDER BY state IS 'MERGED' DESC, (state IS 'MERGED' AND merge_commit IS NOT NULL) DESC,
                                 state IS NOT NULL DESC, attempted DESC LIMIT 1""", (key,))
                    self.db.execute("DELETE FROM pull_requests WHERE pr_url(url)=?", (key,))
                    self.db.execute("INSERT INTO pull_requests(url,state,merge_commit,attempted) VALUES(?,?,?,?)",
                                    (key, cached["state"], cached["merge_commit"], cached["attempted_at"]))
                self.db.execute("PRAGMA user_version=1")

    def rows(self, sql: str, args: tuple = ()) -> list[dict]:
        return [dict(row) for row in self.db.execute(sql, args)]

    def one(self, sql: str, args: tuple = ()) -> dict:
        rows = self.rows(sql, args)
        if not rows:
            raise ValueError("No matching record")
        return rows[0]

    def write(self, sql: str, args: tuple = ()) -> int:
        with self.db:
            cur = self.db.execute(sql, args)
        return cur.lastrowid

    def message(self, chat: str, role: str, text: str) -> None:
        self.write("INSERT INTO messages(chat,role,text,ts) VALUES(?,?,?,?)",
                   (chat, role, text, time.time()))
        self.write("UPDATE chats SET updated=? WHERE id=?", (time.time(), chat))

    def question(self, chat: str, text: str, category: str = "notice", options=None, *, task_id=None, findings=None) -> int:
        return self.write("INSERT INTO inbox(chat,question,created,category,options,task_id,findings) VALUES(?,?,?,?,?,?,?)",
                   (chat, text, time.time(), category, dumps(options or []), task_id, dumps(findings) if findings is not None else None))

    def chat(self, id_: str) -> dict:
        return self.one("SELECT * FROM chats WHERE id=?", (id_,))

    def chats(self, project: str | None = None) -> list[dict]:
        return self.rows("""SELECT c.*, p.name project_name FROM chats c
            JOIN projects p ON p.id=c.project """ +
            ("WHERE project=? " if project else "") +
            "ORDER BY p.name, c.created", (project,) if project else ())

    def transcript(self, chat: str, limit: int = 150) -> list[dict]:
        return list(reversed(self.rows(
            "SELECT * FROM messages WHERE chat=? ORDER BY id DESC LIMIT ?", (chat, limit))))

    def task(self, id_: str) -> dict:
        return self.one("SELECT * FROM tasks WHERE id=?", (id_,))

    def tasks(self, project: str | None = None) -> list[dict]:
        return self.rows("SELECT * FROM tasks " + ("WHERE project=? " if project else "") +
                         "ORDER BY created", (project,) if project else ())

    @contextmanager
    def checking(self, chat: str):
        check_id = "check-" + uuid.uuid4().hex
        # Publish the marker only after acquiring its unique lock.
        with locked(self, check_id, wait=True, remove_on_release=True):
            self.write("INSERT INTO active_checks(id,chat,pid) VALUES(?,?,?)", (check_id, chat, os.getpid()))
            try:
                yield
            finally:
                self.write("DELETE FROM active_checks WHERE id=?", (check_id,))

    def clear_interrupted_checks(self):
        for check in self.rows("SELECT id FROM active_checks"):
            with locked(self, check["id"], remove_on_release=True) as acquired:
                if acquired:
                    self.write("DELETE FROM active_checks WHERE id=?", (check["id"],))

    def revalidate_tasks(self) -> None:
        from .engine import certify
        for task in self.rows("SELECT id,updated FROM tasks WHERE status='verified'"):
            try:
                certify(self, task["id"], revalidate=True)
            except (ValueError, OSError, subprocess.SubprocessError):
                self.write("UPDATE tasks SET status='needs_review' WHERE id=? AND updated=? AND status='verified'",
                           (task["id"], task["updated"]))

    def snapshot(self, verify: bool = True) -> dict:
        if verify:
            self.revalidate_tasks()
        now = time.time()
        usage = self.one("""SELECT COALESCE(SUM(input_tokens),0) input_tokens,
            COALESCE(SUM(cached_tokens),0) cached_tokens,
            COALESCE(SUM(output_tokens),0) output_tokens, SUM(cost) estimated_cost,
            COUNT(*) runs, COUNT(cost) priced_runs,
            COALESCE(SUM(COALESCE(ended,?)-started),0) runtime_seconds FROM runs""", (now,))
        inbox = self.rows("SELECT * FROM inbox WHERE closed IS NULL ORDER BY created")
        usage["waiting_seconds"] = sum(now - item["created"] for item in inbox)
        return {"projects": self.rows("SELECT * FROM projects ORDER BY name"),
                "features": self.rows("SELECT * FROM features ORDER BY created"),
                "chats": self.chats(), "tasks": self.tasks(), "inbox": inbox, "usage": usage}

    def close(self) -> None:
        self.db.close()


def uid(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:10]


def dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)
