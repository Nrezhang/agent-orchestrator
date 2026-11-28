"""SQLite ledger shared by the console, detached runners and local dashboard."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from pathlib import Path


def data_dir() -> Path:
    """Resolve global state independently of the current project."""
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return Path(os.environ.get("AGENT_ORCHESTRATOR_HOME") or base / "agent-orchestrator")


class Store:
    """Small transactional repository; each process owns its connection."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or data_dir()).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(self.root / "orchestrator.sqlite3", timeout=20)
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
            CREATE TABLE IF NOT EXISTS checks (
                id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id),
                command TEXT NOT NULL, exit_code INTEGER NOT NULL, output TEXT NOT NULL,
                revision TEXT NOT NULL, fingerprint TEXT NOT NULL, ts REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id),
                chat TEXT NOT NULL REFERENCES chats(id), verdict TEXT NOT NULL,
                revision TEXT NOT NULL, fingerprint TEXT NOT NULL, ts REAL NOT NULL);
        """)

        if "response_run" not in {row[1] for row in self.db.execute("PRAGMA table_info(lead_questions)")}:
            self.db.execute("BEGIN IMMEDIATE")
            with self.db:
                if "response_run" not in {row[1] for row in self.db.execute("PRAGMA table_info(lead_questions)")}:
                    self.db.execute("ALTER TABLE lead_questions ADD COLUMN response_run TEXT")

        if "definition_of_done" not in {row[1] for row in self.db.execute("PRAGMA table_info(tasks)")}:
            self.db.execute("BEGIN IMMEDIATE")
            with self.db:
                if "definition_of_done" not in {row[1] for row in self.db.execute("PRAGMA table_info(tasks)")}:
                    self.db.execute("ALTER TABLE tasks ADD COLUMN definition_of_done TEXT NOT NULL DEFAULT ''")

        if "category" not in {row[1] for row in self.db.execute("PRAGMA table_info(inbox)")}:
            self.db.execute("BEGIN IMMEDIATE")
            with self.db:
                if "category" not in {row[1] for row in self.db.execute("PRAGMA table_info(inbox)")}:
                    self.db.execute("ALTER TABLE inbox ADD COLUMN category TEXT NOT NULL DEFAULT 'notice'")

        for table, column, definition in (
            ('chats', 'display_after', 'INTEGER NOT NULL DEFAULT 0'),
            ('chats', 'context_after', 'INTEGER NOT NULL DEFAULT 0'),
            ('inbox', 'options', "TEXT NOT NULL DEFAULT '[]'"),
        ):
            if column not in {row[1] for row in self.db.execute(f'PRAGMA table_info({table})')}:
                self.db.execute('BEGIN IMMEDIATE')
                with self.db:
                    if column not in {row[1] for row in self.db.execute(f'PRAGMA table_info({table})')}:
                        self.db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {definition}')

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

    def question(self, chat: str, text: str, category: str = "notice", options=None) -> int:
        return self.write("INSERT INTO inbox(chat,question,created,category,options) VALUES(?,?,?,?,?)",
                   (chat, text, time.time(), category, dumps(options or [])))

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

    def snapshot(self) -> dict:
        from .engine import certify
        for task in self.rows("SELECT * FROM tasks WHERE status='verified'"):
            try:
                certify(self, task["id"])
            except (ValueError, OSError):
                self.write("UPDATE tasks SET status='needs_review' WHERE id=?", (task["id"],))
        now = time.time()
        usage = self.one("""SELECT COALESCE(SUM(input_tokens),0) input_tokens,
            COALESCE(SUM(cached_tokens),0) cached_tokens,
            COALESCE(SUM(output_tokens),0) output_tokens, SUM(cost) estimated_cost,
            COUNT(*) runs, COUNT(cost) priced_runs,
            COALESCE(SUM(COALESCE(ended,?)-started),0) runtime_seconds FROM runs""", (now,))
        inbox = self.rows("SELECT * FROM inbox WHERE closed IS NULL ORDER BY created")
        usage["waiting_seconds"] = sum(now - item["created"] for item in inbox)
        return {"projects": self.rows("SELECT * FROM projects ORDER BY name"),
                "chats": self.chats(), "tasks": self.tasks(), "inbox": inbox, "usage": usage}

    def close(self) -> None:
        self.db.close()


def uid(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:10]


def dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)
