"""Codex-inspired, keyboard-first terminal conversations with a global sidebar."""

from __future__ import annotations

import concurrent.futures
import curses
import locale
import re
import time
import unicodedata

from . import commands
from .store import Store


def clean(text: str) -> str:
    """Keep agent/tool output from injecting terminal escape sequences."""
    return "".join(c if c == "\n" or not unicodedata.category(c).startswith("C") else " " for c in str(text))


def width(text: str) -> int:
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def clip(text: str, columns: int) -> str:
    result = ""
    for char in clean(text).replace("\n", " "):
        if width(result + char) > max(0, columns):
            break
        result += char
    return result


def wrap(text: str, columns: int) -> list[str]:
    lines = []
    columns = max(1, columns)
    for paragraph in clean(text).split("\n"):
        current = ""
        for word in re.findall(r"\S+|\s+", paragraph):
            if word.isspace():
                if current and width(current + word) <= columns:
                    current += word
                continue
            if current and width(current + word) > columns:
                lines.append(current.rstrip())
                current = ""
            for char in word:
                if current and width(current + char) > columns:
                    lines.append(current)
                    current = ""
                current += char
        lines.append(current)
    return lines


def background(root: object, chat: str, text: str) -> str:
    store = Store(root)
    try:
        result = commands.execute(store, chat, text)
        store.message(chat, "desk", result)
        return result
    except (ValueError, OSError) as exc:
        store.message(chat, "error", str(exc))
        return str(exc)
    finally:
        store.close()


def launch(store: Store, selected: str, demo: bool = False) -> None:
    locale.setlocale(locale.LC_ALL, "")
    curses.wrapper(screen, store, selected, demo)


def screen(win: object, store: Store, selected: str, demo: bool) -> None:
    curses.raw()
    curses.curs_set(0)
    win.keypad(True)
    win.timeout(100)
    color = curses.has_colors()
    if color:
        curses.start_color()
        curses.use_default_colors()
        for pair, fg in ((1, curses.COLOR_CYAN), (2, curses.COLOR_GREEN), (3, curses.COLOR_YELLOW),
                         (4, curses.COLOR_RED), (5, curses.COLOR_MAGENTA)):
            curses.init_pair(pair, fg, -1)
    def style(pair: int, bold: bool = False) -> int:
        return (curses.color_pair(pair) if color else 0) | (curses.A_BOLD if bold else 0)

    def put(y: int, x: int, text: str, attr: int = 0, limit: int | None = None) -> None:
        h, w = win.getmaxyx()
        if y < 0 or y >= h or x < 0 or x >= w:
            return
        try:
            win.addstr(y, x, clip(text, min(w - x - 1, limit if limit is not None else w)), attr)
        except curses.error:
            pass

    text, caret, scroll, focus, toast = "", 0, 0, "compose", ""
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    pending = []
    try:
        while True:
            pending = [job for job in pending if not job.done()]
            chats = store.chats()
            if not chats:
                return
            index = next((i for i, c in enumerate(chats) if c["id"] == selected), 0)
            chat = chats[index]
            selected = chat["id"]
            h, w = win.getmaxyx()
            win.erase()
            if w < 66 or h < 16:
                put(0, 0, "Agent Orchestrator: resize to at least 66 columns x 16 rows")
                put(2, 0, "Ctrl-Q to exit; agents keep running")
            else:
                sidebar = min(34, max(23, w // 4)) if w >= 88 else 0
                left = sidebar + 2 if sidebar else 2
                content_w = w - left - 3
                put(0, 2, "Agent Orchestrator", style(1, True))
                put(0, 22, " / " + ("interactive demo" if demo else chat["project_name"]), curses.A_DIM, max(0, w - 54))
                active = store.one("SELECT COUNT(*) n FROM runs WHERE status='running'")["n"]
                inbox = store.one("SELECT COUNT(*) n FROM inbox WHERE closed IS NULL")["n"]
                put(0, max(32, w - 30), f"{active} running   {inbox} need you", style(3) if inbox else curses.A_DIM)
                put(1, 1, "─" * (w - 2), curses.A_DIM)
                if sidebar:
                    put(3, 2, "Conversations", style(1, True))
                    start = max(0, index - max(1, (h - 9) // 3))
                    y, last_project = 5, None
                    for i, entry in enumerate(chats[start:], start):
                        if y >= h - 6:
                            break
                        if entry["project"] != last_project:
                            put(y, 2, entry["project_name"], curses.A_DIM, sidebar - 3)
                            y += 1
                            last_project = entry["project"]
                        attr = curses.A_REVERSE if i == index else 0
                        icon = "●" if entry["status"] == "running" else "!" if entry["status"] in ("failed", "interrupted") else "○"
                        prefix = "  " if entry["role"] == "lead" else "  └ "
                        put(y, 1, prefix + icon + " " + entry["name"], attr, sidebar - 1)
                        y += 1
                        put(y, 5, entry["skill"], style(5), sidebar - 6)
                        y += 2
                    for y in range(2, h - 2):
                        put(y, sidebar, "│", curses.A_DIM)
                    put(h - 3, 2, "Tab  navigate chats", curses.A_DIM, sidebar - 3)
                put(3, left, chat["name"], style(1, True), content_w - 16)
                put(3, w - 17, chat["status"], style(2) if chat["status"] in ("idle", "finished") else style(3))
                put(4, left, f"{chat['role']}  /  {chat['skill']}  /  {chat['branch'] or 'read-only lead'}", curses.A_DIM, content_w)
                lines = []
                for msg in store.transcript(selected):
                    label = {"you": "› You", "agent": "● " + chat["name"], "tool": "↳ Tool", "check": "✓ Check", "error": "! Error"}.get(msg["role"], "◇ Orchestrator")
                    attr = style(1, True) if msg["role"] == "you" else style(4) if msg["role"] == "error" else style(2) if msg["role"] == "agent" else curses.A_DIM
                    lines.append((label, attr))
                    lines.extend((line, 0 if msg["role"] != "tool" else curses.A_DIM) for line in wrap(msg["text"], content_w))
                    lines.append(("", 0))
                available = h - 13
                scroll = max(0, min(scroll, max(0, len(lines) - available)))
                end = len(lines) - scroll
                for y, (line, attr) in enumerate(lines[max(0, end - available):end], 6):
                    put(y, left, line, attr, content_w)
                put(h - 7, left, "─" * content_w, style(1) if focus == "compose" else curses.A_DIM)
                visible = clip(text[max(0, caret - content_w + 4):], content_w - 3)
                put(h - 6, left, "› " + (visible or "Describe work or type /help"), 0 if text else curses.A_DIM)
                put(h - 5, left, "─" * content_w, style(1) if focus == "compose" else curses.A_DIM)
                hint = "Demo: browse chats; /tasks /inbox /usage /help" if demo else "Enter send   /plan   /tasks   /inbox   /skills"
                put(h - 4, left, hint, curses.A_DIM, content_w)
                put(h - 3, left, (f"{len(pending)} command(s) working…  " if pending else "") + toast, style(3), content_w)
                put(h - 1, 2, "Ctrl-N/P chats   PgUp/PgDn scroll   Ctrl-Q exit   background agents survive exit", curses.A_DIM)
                try:
                    curses.curs_set(1 if focus == "compose" else 0)
                    if focus == "compose":
                        offset = max(0, caret - content_w + 4)
                        win.move(h - 6, min(w - 3, left + 2 + width(text[offset:caret])))
                except curses.error:
                    pass
            win.refresh()
            try:
                key = win.get_wch()
            except curses.error:
                continue
            if key == "\x11" or key == "\x03":
                return
            if key == "\t":
                focus = "sidebar" if focus == "compose" else "compose"
            elif key == "\x0e" or (focus == "sidebar" and key == curses.KEY_DOWN):
                selected, scroll = chats[(index + 1) % len(chats)]["id"], 0
            elif key == "\x10" or (focus == "sidebar" and key == curses.KEY_UP):
                selected, scroll = chats[(index - 1) % len(chats)]["id"], 0
            elif key == curses.KEY_PPAGE:
                scroll += max(1, h // 2)
            elif key == curses.KEY_NPAGE:
                scroll = max(0, scroll - max(1, h // 2))
            elif key == "\n" or key == curses.KEY_ENTER:
                if focus == "sidebar":
                    focus = "compose"
                elif text.strip():
                    if text.strip() == "/quit":
                        return
                    if demo and text.split(" ")[0] not in ("/help", "/tasks", "/inbox", "/usage", "/skills"):
                        toast = "Preview only. Open a project to run agents."
                    elif len(pending) >= 2:
                        toast = "Wait for the current commands to finish"
                    else:
                        pending.append(pool.submit(background, store.root, selected, text))
                        toast = ""
                    text, caret, scroll = "", 0, 0
            elif focus == "compose":
                if key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                    if caret:
                        text = text[:caret - 1] + text[caret:]
                        caret -= 1
                elif key == curses.KEY_DC:
                    text = text[:caret] + text[caret + 1:]
                elif key == curses.KEY_LEFT:
                    caret = max(0, caret - 1)
                elif key == curses.KEY_RIGHT:
                    caret = min(len(text), caret + 1)
                elif key in (curses.KEY_HOME, "\x01"):
                    caret = 0
                elif key in (curses.KEY_END, "\x05"):
                    caret = len(text)
                elif key == "\x15":
                    text, caret = text[caret:], 0
                elif isinstance(key, str) and key.isprintable() and len(text) < 16000:
                    text = text[:caret] + key + text[caret:]
                    caret += 1
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
