"""Lead conversation beside a live, keyboard-driven agent workspace."""

from __future__ import annotations

import ast
import concurrent.futures
import curses
from functools import lru_cache
import json
import locale
import re
import shlex
import sys
import time
import unicodedata

from . import commands
from .graph import active_tree
from .inbox import choices
from .store import Store


def clean(text: str) -> str:
    """Keep agent/tool output from injecting terminal escape sequences."""
    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]", "", str(text))
    return "".join(c if c == "\n" or not unicodedata.category(c).startswith("C") else " " for c in str(text))


def width(text: str) -> int:
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def clip(text: str, columns: int) -> str:
    result, used = [], 0
    for char in clean(text).replace("\n", " "):
        size = width(char)
        if used + size > max(0, columns):
            break
        result.append(char)
        used += size
    return "".join(result)


@lru_cache(maxsize=256)
def wrap(text: str, columns: int) -> list[str]:
    lines = []
    columns = max(1, columns)
    for paragraph in clean(text).split("\n"):
        current, used = "", 0
        for word in re.findall(r"\S+|\s+", paragraph):
            size = width(word)
            if word.isspace():
                if current and used + size <= columns:
                    current += word
                    used += size
                continue
            if current and used + size > columns:
                lines.append(current.rstrip())
                current, used = "", 0
            for char in word:
                size = width(char)
                if current and used + size > columns:
                    lines.append(current)
                    current, used = "", 0
                current += char
                used += size
        lines.append(current)
    return lines


def desk_text(text: str, details: bool = False) -> str:
    """Present system feedback and expand recorded skill paths on request."""
    heading, newline, body = text.partition("\n")
    if heading == "Message queued for Lead:":
        return text
    if newline and re.fullmatch(r".+ \([\w-]+\) finished\.", heading):
        heading = re.sub(r" \(c-[\w-]+\) finished\.$", " finished.", heading)
        return heading + newline + agent_text(body)
    count = re.fullmatch(r"(\d+) tasks added\.(?: Use /features to see their progress\.| /tasks to inspect; /dispatch TASK_ID to run\.)?", text)
    if count:
        return "" if count[1] == "0" else f"{count[1]} tasks added to the team."
    if re.fullmatch(r"Using [^\n]+ \| [^\n]+", text):
        return text if details else ""
    if re.match(r"^(?:Started|Lead started) r-[\w-]+$", text) or text == "Workspace assistant | current folder":
        return ""
    try:
        value = json.loads(text)
    except (ValueError, TypeError, RecursionError):
        value = None
    if isinstance(value, dict) and value and all(isinstance(path, str) and path.endswith("SKILL.md") for path in value.values()):
        if details:
            return "Available skills:\n" + "\n".join(f"{name}: {path}" for name, path in value.items())
        return "Available skills: " + ", ".join(value)
    if text == "Nothing deployed, merged, or pushed.":
        return "Your changes are still local; nothing has been published."
    return text


def agent_text(text: str) -> str:
    """Render structured plan responses as conversation, retaining raw ledger data."""
    value = text.strip()
    if value.startswith("```json\n") and value.endswith("```"):
        value = value[8:-3]
    elif value.startswith("```\n") and value.endswith("```"):
        value = value[4:-3]
    try:
        plan = json.loads(value)
    except (ValueError, TypeError, RecursionError):
        return text
    if not isinstance(plan, dict):
        return text
    if set(plan) <= {"answer", "question"} and isinstance(plan.get("answer"), str) and plan["answer"]:
        return plan["answer"]
    if set(plan) == {"operation"}:
        operation = plan["operation"]
        if (not isinstance(operation, dict) or set(operation) - {"action", "feature", "task", "instructions"}
                or operation.get("action") not in ("status", "repair", "check", "review", "retry")
                or not all(isinstance(v, str) and v.strip() for v in operation.values())):
            return text
        return "\n".join(f"{key.capitalize()}: {operation[key]}" for key in
                         ("action", "feature", "task", "instructions") if key in operation)
    sections = [plan["summary"]] if isinstance(plan.get("summary"), str) else []
    if isinstance(plan.get("question"), str) and plan["question"]:
        if not set(plan) <= {"answer", "summary", "question", "options", "tasks", "features", "review_skill"}:
            return text
        sections.append(plan["question"])
        try:
            options = choices(plan)
        except RecursionError:
            return text
        if options:
            sections.append("\n".join("• " + option["label"] for option in options))
        if not (plan.get("features") or plan.get("tasks")):
            return "\n\n".join(sections)
    if plan.get("verdict") in ("pass", "fail", "blocked") and isinstance(plan.get("findings"), list):
        from .engine import review_result
        try:
            verdict, findings = review_result(plan)
        except ValueError:
            return text
        heading = 'Verification unavailable' if verdict == 'blocked' else 'Changes needed' if verdict == 'fail' else 'Review passed'
        notes = plan.get('notes', [])
        notes = [notes] if isinstance(notes, str) else notes if isinstance(notes, list) else []
        return "\n".join([heading, *sections, *("• " + str(item) for item in findings), *(str(item) for item in notes)])
    if "searches" in plan or "installs" in plan:
        if not set(plan) <= {"summary", "searches", "installs"}:
            return text
        searches, installs = plan.get("searches", []), plan.get("installs", [])
        if not isinstance(searches, list) or not isinstance(installs, list):
            return text
        for query in searches:
            if not isinstance(query, str):
                return text
            sections.append("Search: " + query)
        for item in installs:
            if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("skill", "source", "reason")):
                return text
            sections.append(f"Install: {item['skill']}\nSource: {item['source']}\nReason: {item['reason']}")
        return "\n\n".join(sections) or text
    if isinstance(plan.get("features"), list):
        groups = plan["features"]
        if not set(plan) <= {"features", "review_skill", "summary", "question", "options"}:
            return text
        for group in groups:
            if (not isinstance(group, dict) or not isinstance(group.get("id") or group.get("title"), str)
                    or not isinstance(group.get("tasks"), list)):
                return text
    elif sections and isinstance(plan.get("tasks"), list):
        if not set(plan) <= {"summary", "tasks", "question", "options", "review_skill"}:
            return text
        groups = [plan]
    else:
        return text
    for group in groups:
        if not isinstance(group, dict):
            continue
        if group is not plan:
            if isinstance(group.get("title"), str):
                sections.append(group["title"])
            if isinstance(group.get("id"), str):
                sections.append("Feature ID: " + group["id"])
            if isinstance(group.get("criteria"), str):
                sections.append(group["criteria"])
            dependency = group.get("depends_on")
            if isinstance(dependency, str) and dependency:
                sections.append("Depends on: " + dependency)
        tasks = group.get("tasks")
        if isinstance(tasks, list):
            entries = []
            for task in tasks:
                if (not isinstance(task, dict) or not isinstance(task.get("title"), str)
                        or not set(task) <= {"title", "skill", "prompt", "definition_of_done"}
                        or not all(isinstance(v, str) for v in task.values())):
                    return text
                lines = ["• " + task["title"]]
                for key, label in (("skill", "Skill"), ("prompt", "Scope"), ("definition_of_done", "Definition of done")):
                    if isinstance(task.get(key), str) and task[key]:
                        lines.append(f"  {label}: {task[key]}")
                entries.append("\n".join(lines))
            if entries:
                sections.append("Proposed tasks:\n" + "\n".join(entries))
    if isinstance(plan.get("review_skill"), str) and plan["review_skill"]:
        sections.append("Review skill: " + plan["review_skill"])
    return "\n\n".join(sections) or text


def activity_text(role: str, text: str, details: bool) -> str:
    """Describe the ledger record using only the outcome it actually contains."""
    if role == "check":
        match = re.match(r"exit (-?\d+):[ \t]+", text)
        if match:
            try:
                argv, end = json.JSONDecoder().raw_decode(text, match.end())
            except (ValueError, RecursionError):
                return text
            if isinstance(argv, list) and all(isinstance(arg, str) for arg in argv):
                trailing, _, output = text[end:].partition("\n")
                if trailing.strip():
                    return text
                passed = match[1] == "0"
                result = "Passed" if passed else f"Failed (exit {match[1]})"
                heading = f"{result}: {shlex.join(argv)}"
                return heading + ("\n" + output if output and (details or not passed) else "")
    if role == "tool" and text.startswith("Changes: "):
        try:
            changes, end = json.JSONDecoder().raw_decode(text, len("Changes: "))
        except (ValueError, RecursionError):
            return text
        if isinstance(changes, list) and changes and all(isinstance(c, dict) and
                isinstance(c.get("path"), str) and isinstance(c.get("kind"), str) for c in changes):
            summary = "\n".join(f"{c['kind'].capitalize()}: {c['path']}" for c in changes)
            return summary + text[end:] + ("\n" + text if details else "")
    if role == "error" and text.startswith("{"):
        # The runner also stores provider error dictionaries using Python's repr.
        try:
            error = ast.literal_eval(text)
        except (ValueError, TypeError, SyntaxError, RecursionError):
            return text
        if isinstance(error, dict) and isinstance(error.get("message"), str) and error["message"].strip():
            return error["message"] + ("\n" + text if details else "")
    return text


def conversation_label(entry: dict) -> str:
    return entry["name"]


def lead_for(chats: list[dict], selected: dict) -> dict:
    return next((chat for chat in chats if chat.get("role") == "lead" and chat.get("project") == selected.get("project")), selected)


def task_for(tasks: list[dict], chat: dict) -> dict | None:
    source = chat["parent"] if chat["role"] == "reviewer" else chat["id"]
    return next((task for task in tasks if task["chat"] == source), None)


def display_status(chat: dict, task: dict | None) -> str:
    if chat["status"] in ("running", "failed", "interrupted"):
        return chat["status"]
    if chat["role"] == "reviewer" and chat.get("verdict") == "fail":
        return "changes_needed"
    if chat["role"] == "reviewer" and chat.get("verdict") == "blocked":
        return "verification_blocked"
    if task and chat["role"] == "worker":
        return "verified (recorded)" if task["status"] == "verified" else task["status"]
    return chat["status"]


def status_color(status: str) -> int:
    return 4 if status in ("failed", "blocked", "interrupted", "changes_needed") else 3 if status in ("needs_review", "queued", "preparing", "verification_blocked") else 2 if status in ("verified", "verified (recorded)") else 1 if status == "running" else 5


def detail_sections(chat: dict, task: dict | None, messages: list[dict], evidence: str) -> list[tuple[str, str]]:
    progress = next((agent_text(msg["text"]) for msg in reversed(messages) if msg["role"] == "agent"), "No progress update yet.")
    activity = next((msg["text"] for msg in reversed(messages) if msg["role"] in ("tool", "check", "error")), "No tool activity yet.")
    return [
        ("TASK", task["title"] if task else "Coordinate the project and resolve team questions."),
        ("SKILL", chat["skill"] or "General workspace assistant"),
        ("DEFINITION OF DONE", task.get("definition_of_done") or "Not recorded separately; see the task brief below." if task else "Assign scoped work, resolve decisions, and collect checks and independent reviews."),
        ("APPROACH & PROGRESS", progress),
        ("LATEST ACTIVITY", activity),
        ("CHECKS & REVIEW", evidence),
        ("TASK BRIEF", task["prompt"] if task else "Describe the outcome you want in the Lead chat."),
        ("WORKTREE", chat["cwd"] if task else "Project workspace"),
    ]


def readable_status(status):
    return {"idle": "Ready", "running": "Working", "finished": "Turn finished",
            "verification_blocked": "Verification unavailable", "needs_review": "Awaiting review", "queued": "Waiting", "preparing": "Getting ready",
            "blocked": "Needs attention", "failed": "Needs attention", "interrupted": "Stopped",
            "verified (recorded)": "Verified (recorded)"}.get(status, status.replace("_", " ").capitalize())


def brief(text, columns, limit=6):
    """Keep the overview readable; full original output remains one key away."""
    text = agent_text(text)
    text = re.sub(r"```[^\n]*\n.*?(?:```|$)", "[Code available in full output]", text, flags=re.S)
    if text.lstrip().startswith(("#!/", "set -e", "{", "[")):
        text = "Technical output available. Press Ctrl-R to read it."
    lines = wrap(text, columns)
    if len(lines) > limit:
        return lines[:limit - 1] + ["… Ctrl-R to read the full message"]
    return lines


def transcript_lines(messages, name, columns, style, raw=False):
    lines = []
    tools_hidden = False
    for msg in messages:
        role = msg["role"]
        if role == "tool" and not raw:
            if not tools_hidden:
                lines.extend([("Activity details hidden · Ctrl-R to show", curses.A_DIM), ("", 0)])
            tools_hidden = True
            continue
        tools_hidden = False
        body = msg["text"] if raw else desk_text(msg["text"]) if role == "desk" else agent_text(msg["text"]) if role == "agent" else msg["text"]
        if not body:
            continue
        label = {"you": "You", "agent": name, "tool": "Activity", "check": "Checks", "error": "Needs attention", "desk": "Update"}.get(role, "Update")
        pair = 4 if role == "error" else 2 if role == "agent" else 1
        lines.append((label, style(pair, True)))
        content = wrap(body, columns) if raw else brief(body, columns, 8)
        lines.extend((line, curses.A_DIM if role in ("tool", "desk") else 0) for line in content)
        lines.append(("", 0))
    return lines


class InputBuffer:
    """Keep terminal paste delimiters and pasted newlines out of command handling."""

    def __init__(self):
        self.sequence = ""
        self.pasting = False
        self.paste = []

    def feed(self, keys):
        events = []
        for key in keys:
            if not isinstance(key, str):
                if not self.pasting:
                    events.append(key)
                continue
            self.sequence += key
            marker = "\x1b[201~" if self.pasting else "\x1b[200~"
            while self.sequence and not marker.startswith(self.sequence):
                char, self.sequence = self.sequence[0], self.sequence[1:]
                if self.pasting:
                    if len(self.paste) < 16000:
                        self.paste.append(char)
                else:
                    events.append(char)
            if self.sequence == marker:
                self.sequence = ""
                if self.pasting:
                    events.append(("paste", clean("".join(self.paste).replace("\r\n", "\n").replace("\r", "\n"))))
                    self.paste = []
                self.pasting = not self.pasting
        return events


def read_input(win, buffer):
    try:
        keys = [win.get_wch()]
    except curses.error:
        if buffer.sequence == "\x1b" and not buffer.pasting:
            buffer.sequence = ""
            return ["\x1b"]
        return []
    win.timeout(0)
    try:
        for _ in range(65535):
            try:
                keys.append(win.get_wch())
            except curses.error:
                break
    finally:
        win.timeout(20)
    return buffer.feed(keys)


def background(root: object, chat: str, text: str, images=(), *, configuration_ids=None, inbox_id=None, inbox_revision=None) -> str:
    store = Store(root)
    try:
        result = commands.execute(store, chat, text, images, configuration_ids=configuration_ids, inbox_id=inbox_id, inbox_revision=inbox_revision)
        store.message(chat, "desk", result)
        return result
    except (ValueError, OSError) as exc:
        store.message(chat, "error", str(exc))
        raise
    finally:
        store.close()


def launch(store: Store, selected: str, demo: bool = False) -> None:
    from .textual_ui import launch as launch_widgets
    launch_widgets(store, selected, demo)


def screen(win: object, store: Store, selected: str, demo: bool) -> None:
    curses.raw()
    curses.curs_set(0)
    win.keypad(True)
    win.timeout(20)
    try:
        curses.mousemask(curses.ALL_MOUSE_EVENTS)
        curses.mouseinterval(0)
        curses.set_escdelay(25)
    except curses.error:
        pass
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
    input_buffer = InputBuffer()
    inspect_scroll, inspector_mode = 0, "overview"
    raw_output = False
    snapshot, refreshed = {}, 0.0
    drafts = {}
    transcript_cache = {}
    chats_cache, chats_refreshed = [], 0.0
    activity_cache = {}

    def transcript(chat_id, name, columns):
        key = (chat_id, columns, raw_output)
        cached = transcript_cache.get(key)
        now = time.monotonic()
        if cached is None or now - cached[0] >= 0.5:
            messages = store.transcript(chat_id)
            lines = cached[2] if cached and cached[1] == messages else transcript_lines(messages, name, columns, style, raw_output)
            if len(transcript_cache) >= 8:
                transcript_cache.clear()
            transcript_cache[key] = (now, messages, lines)
        return transcript_cache[key][2]

    try:
        while True:
            pending = [job for job in pending if not job.done()]
            if not chats_cache or time.monotonic() - chats_refreshed >= 0.5:
                all_chats = store.chats()
                chats_cache = active_tree(store.db, all_chats)
                if chats_cache and not any(c["id"] == selected for c in chats_cache):
                    previous = next((c for c in all_chats if c["id"] == selected), chats_cache[0])
                    selected = lead_for(chats_cache, previous)["id"]
                chats_refreshed = time.monotonic()
                activity_cache.clear()
            chats = chats_cache
            if not chats:
                return
            index = next((i for i, c in enumerate(chats) if c["id"] == selected), 0)
            chat = chats[index]
            selected = chat["id"]
            lead = lead_for(chats, chat)
            lead_id = lead["id"]
            h, w = win.getmaxyx()
            win.erase()
            card_hits = []
            if w < 66 or h < 16:
                put(0, 0, "Overseer: resize to at least 66 columns x 16 rows")
                put(2, 0, "Ctrl-Q to exit; agents keep running")
            else:
                if time.monotonic() - refreshed >= 0.5 or not snapshot:
                    snapshot = {"tasks": store.tasks(), "inbox": store.rows("SELECT id FROM inbox WHERE closed IS NULL")}
                    refreshed = time.monotonic()
                tasks = snapshot["tasks"]
                active = sum(entry["status"] == "running" for entry in chats)
                inbox = len(snapshot["inbox"])
                put(0, 2, "OVERSEER", style(1, True))
                put(0, 12, " / " + ("demo" if demo else chat["project_name"]), curses.A_DIM, w - 47)
                put(0, w - 29, f"{active} working  /  {inbox} questions", style(3) if inbox else style(2))
                put(1, 1, "─" * (w - 2), style(1))
                wide = w >= 110
                divider = w // 2 if wide else w
                main_x, main_w = 2, divider - 4
                team_x, team_w = (divider + 2, w - divider - 4) if wide else (2, w - 4)
                show_main, show_team = wide or focus == "compose", wide or focus == "sidebar"
                if wide:
                    for y in range(2, h - 1):
                        put(y, divider, "│", style(1))
                if show_main:
                    put(3, main_x, "Chat with Lead  /  " + readable_status(lead["status"]), style(1, True), main_w)
                    put(4, main_x, "Full output · Ctrl-R for summary" if raw_output else "Tell Lead what you want to build or change", curses.A_DIM, main_w)
                    lines = transcript(lead_id, "Lead", min(main_w, 78))
                    available = max(1, h - 14)
                    scroll = max(0, min(scroll, max(0, len(lines) - available)))
                    end = len(lines) - scroll
                    for y, (line, attr) in enumerate(lines[max(0, end - available):end], 6):
                        put(y, main_x, line, attr, main_w)
                if show_team:
                    put(3, team_x, f"Your team  /  {active} working", style(5, True), team_w)
                    if inspector_mode == "overview":
                        put(4, team_x, "Click an agent to open · ↑/↓ choose · Enter open", curses.A_DIM, team_w)
                        slots = max(1, (h - 9) // 7)
                        start = max(0, min(index - slots // 2, len(chats) - slots))
                        for row, entry in enumerate(chats[start:start + slots]):
                            y = 6 + row * 7
                            indent = min(entry.get("graph_depth", 0), 4) * 2
                            box_x, box_w = team_x + indent, team_w - indent
                            if indent:
                                for rail_y in range(y - 1, y + 3):
                                    put(rail_y, box_x - 2, "│", style(5), 1)
                                put(y + 2, box_x - 2, "├─", style(5), 2)
                            if entry["id"] not in activity_cache:
                                activity_cache[entry["id"]] = store.rows("SELECT text FROM messages WHERE chat=? AND role='agent' ORDER BY id DESC LIMIT 1", (entry["id"],))
                            recent = activity_cache[entry["id"]]
                            state = display_status(entry, task_for(tasks, entry))
                            review_failed = entry["role"] == "reviewer" and recent and agent_text(recent[0]["text"]).startswith("Changes needed")
                            if review_failed and state not in ("running", "failed", "interrupted"):
                                state = "changes_needed"
                            chosen = entry["id"] == selected
                            attr = style(status_color(state), chosen)
                            for offset in range(6):
                                put(y + offset, box_x, " " * box_w, attr, box_w)
                            put(y, box_x, "┌" + ((" Selected · Enter to open ".ljust(box_w - 2, "─")) if chosen else "─" * (box_w - 2)) + "┐", attr, box_w)
                            for offset in (1, 2, 3, 4):
                                put(y + offset, box_x, "│", attr, 1)
                                put(y + offset, box_x + box_w - 1, "│", attr, 1)
                            label = ("› " if chosen else "  ") + conversation_label(entry)
                            if width(label) > box_w - 4:
                                label = clip(label, box_w - 5) + "…"
                            put(y + 1, box_x + 2, label, attr, box_w - 4)
                            put(y + 2, box_x + 2, readable_status(state), attr, box_w - 4)
                            parent = next((c for c in chats if c["id"] == entry.get("parent")), None)
                            relation = (("Reviewing: " if entry["role"] == "reviewer" else "Assigned by: ") + parent["name"] if parent else "Plans work and handles your questions" if entry["role"] == "lead" else "Working independently")
                            put(y + 3, box_x + 2, relation, attr, box_w - 4)
                            activity = " ".join(brief(recent[0]["text"], box_w - 4, 2)[:1]) if recent else "Updates will appear here"
                            put(y + 4, box_x + 2, activity, attr, box_w - 4)
                            put(y + 5, box_x, "└" + "─" * (box_w - 2) + "┘", attr, box_w)
                            card_hits.append((y, y + 5, box_x, box_x + box_w, entry["id"]))
                        put(h - 3, team_x, f"{index + 1}/{len(chats)} agents · ↑/↓ browse", curses.A_DIM, team_w)
                    else:
                        put(4, team_x, "‹ All agents · Esc or click to go back", style(5, True), team_w)
                        put(6, team_x, "Activity / " + chat["name"], style(5, True), team_w)
                        detail = transcript(selected, chat["name"], min(team_w, 78))
                        available = max(1, h - 12)
                        inspect_scroll = max(0, min(inspect_scroll, max(0, len(detail) - available)))
                        end = len(detail) - inspect_scroll
                        for y, (line, attr) in enumerate(detail[max(0, end - available):end], 8):
                            put(y, team_x, line, attr, team_w)
                        put(h - 3, team_x, "Ctrl-R full output / summary · PgUp/PgDn scroll", curses.A_DIM, team_w)
                compose_w = main_w if wide else w - 4
                if show_main:
                    put(h - 7, 2, "─" * compose_w, style(1))
                    put(h - 6, 2, "Message Lead: " + (clip(text[max(0, caret - compose_w + 16):], compose_w - 15) or "What would you like to do?"), 0 if text else curses.A_DIM, compose_w)
                    put(h - 5, 2, "─" * compose_w, style(1))
                    put(h - 4, 2, "Enter to send · Tab to " + ("agents" if focus == "compose" else "main chat"), curses.A_DIM, compose_w)
                    put(h - 3, 2, ("Working… " if pending else "") + toast, style(3), compose_w)
                elif not wide:
                    put(h - 2, 2, "Tab returns to the Lead chat · Enter to compose", style(1), w - 4)
                put(h - 1, 2, "Ctrl-R full output / summary · Ctrl-O open agent · Ctrl-Q exit", curses.A_DIM, w - 4)
                try:
                    curses.curs_set(1 if focus == "compose" else 0)
                    if focus == "compose":
                        offset = max(0, caret - compose_w + 16)
                        win.move(h - 6, min(2 + compose_w - 1, 16 + width(text[offset:caret])))
                except curses.error:
                    pass
            win.refresh()
            for key in read_input(win, input_buffer):
                if isinstance(key, tuple) and key[0] == "paste":
                    focus = "compose"
                    pasted = key[1][:max(0, 16000 - len(text))]
                    text = text[:caret] + pasted + text[caret:]
                    caret += len(pasted)
                    continue
                if key == "\x11" or key == "\x03":
                    return
                if key == curses.KEY_MOUSE:
                    try:
                        _, mx, my, _, buttons = curses.getmouse()
                    except curses.error:
                        continue
                    if not buttons & (curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED | curses.BUTTON1_DOUBLE_CLICKED):
                        continue
                    if w >= 110 and mx < w // 2:
                        focus = "compose"
                    elif inspector_mode == "conversation" and my == 4:
                        inspector_mode, focus = "overview", "sidebar"
                    else:
                        for top, bottom, left, right, target in card_hits:
                            if top <= my <= bottom and left <= mx < right:
                                selected, inspect_scroll = target, 0
                                next_lead = lead_for(chats, next(c for c in chats if c["id"] == target))["id"]
                                if next_lead != lead_id:
                                    drafts[lead_id] = (text, caret)
                                    text, caret = drafts.get(next_lead, ("", 0))
                                    lead_id, scroll = next_lead, 0
                                inspector_mode, focus = "conversation", "sidebar"
                                break
                elif key == "\x1b":
                    inspector_mode, inspect_scroll = "overview", 0
                elif key == "\t":
                    focus = "sidebar" if focus == "compose" else "compose"
                elif key == "\x0e" or (focus == "sidebar" and key == curses.KEY_DOWN):
                    index = (index + 1) % len(chats)
                    selected, inspect_scroll = chats[index]["id"], 0
                    next_lead = lead_for(chats, chats[index])["id"]
                    if next_lead != lead_id:
                        drafts[lead_id] = (text, caret)
                        text, caret = drafts.get(next_lead, ("", 0))
                        lead_id, scroll = next_lead, 0
                elif key == "\x10" or (focus == "sidebar" and key == curses.KEY_UP):
                    index = (index - 1) % len(chats)
                    selected, inspect_scroll = chats[index]["id"], 0
                    next_lead = lead_for(chats, chats[index])["id"]
                    if next_lead != lead_id:
                        drafts[lead_id] = (text, caret)
                        text, caret = drafts.get(next_lead, ("", 0))
                        lead_id, scroll = next_lead, 0
                elif key == "\x12":
                    raw_output = not raw_output
                    scroll, inspect_scroll = 0, 0
                elif key == "\x0f":
                    inspector_mode = "conversation" if inspector_mode == "overview" else "overview"
                    inspect_scroll, focus = 0, "sidebar"
                elif key == curses.KEY_PPAGE:
                    if focus == "sidebar":
                        inspect_scroll = max(0, inspect_scroll + (1 if inspector_mode == "conversation" else -1) * max(1, h // 2))
                    else:
                        scroll += max(1, h // 2)
                elif key == curses.KEY_NPAGE:
                    if focus == "sidebar":
                        inspect_scroll = max(0, inspect_scroll + (-1 if inspector_mode == "conversation" else 1) * max(1, h // 2))
                    else:
                        scroll = max(0, scroll - max(1, h // 2))
                elif key == "\n" or key == curses.KEY_ENTER:
                    if focus == "sidebar":
                        inspector_mode, inspect_scroll = "conversation", 0
                    elif text.strip():
                        if text.strip() == "/quit":
                            return
                        if demo and text.split(" ")[0] not in ("/help", "/tasks", "/inbox", "/usage", "/skills"):
                            toast = "Preview only. Open a project to run agents."
                        elif len(pending) >= 2:
                            toast = "Wait for the current commands to finish"
                        else:
                            pending.append(pool.submit(background, store.root, lead_id, text))
                            toast = ""
                        text, caret, scroll = "", 0, 0
                elif focus == "compose" or (isinstance(key, str) and key.isprintable()):
                    focus = "compose"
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
