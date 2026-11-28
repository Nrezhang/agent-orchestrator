"""Global entry point; interactive by default, scriptable when requested."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import commands, demo, engine, features, skills, tui, web
from .store import Store, dumps, data_dir


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="overseer", description="Local control center for skill-assigned Codex agents")
    p.add_argument("--version", action="version", version="Agent Orchestrator 0.1.0")
    sub = p.add_subparsers(dest="command")
    console = sub.add_parser("open", help="open a project's conversations")
    console.add_argument("project", nargs="?", default=".")
    console.add_argument("--chat")
    preview = sub.add_parser("demo", help="preview a synthetic team without model calls")
    preview.add_argument("--snapshot", action="store_true")
    status = sub.add_parser("status", help="global project/task/inbox/usage snapshot")
    status.add_argument("--json", action="store_true")
    sub.add_parser("chats", help="list all project conversations")
    plan = sub.add_parser("plan", help="ask a lead to create skill-assigned tasks")
    plan.add_argument("request")
    plan.add_argument("--project", default=".")
    send = sub.add_parser("send", help="send a message or slash command to a chat")
    send.add_argument("chat")
    send.add_argument("message")
    sk = sub.add_parser("skills", help="discover or install skills using npx skills")
    sk.add_argument("action", choices=("bootstrap", "setup", "list", "find", "install"))
    sk.add_argument("args", nargs="*")
    task = sub.add_parser("task", help="create, inspect or dispatch tasks")
    task.add_argument("action", choices=("list", "add", "dispatch", "show"))
    task.add_argument("value", nargs="?")
    task.add_argument("--skill")
    task.add_argument("--project", default=".")
    verify = sub.add_parser("verify", help="record a check against the worker's current code")
    verify.add_argument("task")
    verify.add_argument("argv", nargs=argparse.REMAINDER)
    review = sub.add_parser("review", help="start an independent skill-assigned QA reviewer")
    review.add_argument("task")
    review.add_argument("--skill", default="verification-before-completion")
    inbox = sub.add_parser("inbox", help="list human decisions or answer an item")
    inbox.add_argument("--answer", type=int)
    inbox.add_argument("text", nargs="?")
    sub.add_parser("recover", help="mark interrupted runners; preserve branches and chats")
    browser = sub.add_parser("web", help="serve a read-only dashboard on localhost")
    browser.add_argument("--port", type=int, default=4780)
    browser.add_argument("--demo", action="store_true", help="serve a temporary synthetic team without provider calls")
    watcher = sub.add_parser("watch", help="monitor completions; optionally send desktop notifications")
    watcher.add_argument("--notify", action="store_true")
    watcher.add_argument("--interval", type=float, default=3)
    sub.add_parser("_maintain", help=argparse.SUPPRESS)
    runner = sub.add_parser("_run", help=argparse.SUPPRESS)
    runner.add_argument("id")
    return p


def lead(store: Store, path: str) -> dict:
    project = engine.project(store, Path(path))
    return store.one("SELECT * FROM chats WHERE project=? AND role='lead'", (project["id"],))


def notify(text: str) -> None:
    """Notification arguments remain data, never shell or AppleScript source."""
    if sys.platform == "darwin":
        script = 'on run argv\ndisplay notification (item 1 of argv) with title "Agent Orchestrator"\nend run'
        subprocess.run(["osascript", "-e", script, text], timeout=10, check=False)
    elif __import__("shutil").which("notify-send"):
        subprocess.run(["notify-send", "Agent Orchestrator", text], timeout=10, check=False)


def watch(store: Store, interval: float, notifications: bool) -> None:
    if not 0.2 <= interval <= 60:
        raise ValueError("Interval must be between 0.2 and 60 seconds")
    cursor = store.one("SELECT COALESCE(MAX(id),0) id FROM inbox")["id"]
    print("Agent Orchestrator monitoring; Ctrl-C stops the monitor. Agents continue.", flush=True)
    while True:
        engine.recover(store)
        for item in store.rows("SELECT * FROM inbox WHERE id>? ORDER BY id", (cursor,)):
            chat = store.chat(item["chat"])
            text = f"{chat['name']}: {item['question']}"
            print(text, flush=True)
            if notifications:
                notify(text[:300])
            cursor = item["id"]
        time.sleep(interval)


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command == "web" and args.demo:
        with tempfile.TemporaryDirectory(prefix="overseer-web-demo-") as tmp:
            store = Store(Path(tmp))
            demo.seed(store)
            store.close()
            web.serve(Path(tmp), args.port)
        return 0
    if args.command == "demo":
        with tempfile.TemporaryDirectory(prefix="agent-orchestrator-demo-") as tmp:
            store = Store(Path(tmp))
            try:
                selected = demo.seed(store)
                if args.snapshot or not sys.stdin.isatty():
                    print(dumps(store.snapshot()))
                else:
                    tui.launch(store, selected, demo=True)
            finally:
                store.close()
        return 0
    if args.command == '_maintain' and not (data_dir() / 'orchestrator.sqlite3').exists():
        return 0
    store = Store()
    try:
        if args.command in (None, "open"):
            selected = lead(store, getattr(args, "project", "."))
            chat = getattr(args, "chat", None) or selected["id"]
            store.chat(chat)
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                print("Open Agent Orchestrator in a terminal, or use status --json / send CHAT MESSAGE.", file=sys.stderr)
                return 2
            engine.recover(store)
            with features.monitor_prs(store.root):
                tui.launch(store, chat)
        elif args.command == '_maintain':
            from . import recovery
            recovery.maintain(store)
        elif args.command == "_run":
            engine.run(store, args.id)
        elif args.command == "status":
            for task in store.tasks():
                if task["status"] == "verified":
                    engine.certify(store, task["id"])
            snapshot = store.snapshot()
            if args.json:
                print(dumps(snapshot))
            else:
                print(f"Agent Orchestrator | {len(snapshot['projects'])} projects | {len(snapshot['inbox'])} need you")
                for chat in snapshot["chats"]:
                    print(f"{chat['id']}  {chat['project_name']}/{chat['name']}  {chat['status']}  [{chat['skill']}]")
                print(dumps(snapshot["usage"]))
        elif args.command == "chats":
            for chat in store.chats():
                print(f"{chat['id']}  {chat['project_name']}/{chat['name']}  {chat['status']}  [{chat['skill']}]")
        elif args.command == "send":
            print(commands.execute(store, args.chat, args.message))
        elif args.command == "plan":
            chat = lead(store, args.project)
            print(engine.start(store, chat["id"], args.request, "plan"))
        elif args.command == "skills":
            if args.action == "bootstrap":
                print(skills.bootstrap())
            elif args.action == "setup":
                print(skills.bootstrap())
                for source, name in dict.fromkeys(skills.PRESETS.values()):
                    print(skills.install(source, name))
            elif args.action == "list":
                print(dumps({k: str(v) for k, v in skills.catalog().items()}))
            elif args.action == "find":
                skills.resolve("find-skills")
                print(skills.run(["npx", "--yes", "skills", "find", *args.args], Path.cwd()))
            elif len(args.args) == 2:
                print(skills.install(*args.args))
            else:
                raise ValueError("Usage: overseer skills install SOURCE NAME")
        elif args.command == "task":
            if args.action == "list":
                print(dumps(store.tasks()))
            elif args.action == "show":
                task = store.task(args.value)
                print(dumps({"task": task,
                    "checks": store.rows("SELECT * FROM checks WHERE task=?", (args.value,)),
                    "reviews": store.rows("SELECT * FROM reviews WHERE task=?", (args.value,))}))
            elif args.action == "dispatch":
                print(engine.dispatch(store, args.value))
            else:
                if not args.value or not args.skill:
                    raise ValueError("Usage: agent-orchestrator task add DESCRIPTION --skill NAME [--project PATH]")
                chat = lead(store, args.project)
                print(engine.add_task(store, chat["project"], args.value, args.skill))
        elif args.command == "verify":
            command = args.argv[1:] if args.argv and args.argv[0] == "--" else args.argv
            code = engine.operator_verify(store, args.task, command)
            engine.pump(store)
            print(f"Verification recorded: exit {code}")
            return 0 if code == 0 else 1
        elif args.command == "review":
            print(engine.review(store, args.task, args.skill))
        elif args.command == "inbox":
            if args.answer is None:
                print(dumps(store.snapshot()["inbox"]))
            else:
                item = store.one("SELECT * FROM inbox WHERE id=?", (args.answer,))
                if not args.text:
                    raise ValueError("Supply answer text")
                print(commands.execute(store, item["chat"], f"/answer {args.answer} {args.text}"))
        elif args.command == "recover":
            print(f"Recovered {engine.recover(store)} interrupted runners")
        elif args.command == "web":
            with features.monitor_prs(store.root, revalidate_tasks=True):
                web.serve(store.root, args.port, monitor_limits=True)
        elif args.command == "watch":
            with features.monitor_prs(store.root):
                watch(store, args.interval, args.notify)
        return 0
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"overseer: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        store.close()
