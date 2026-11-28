"""Shared console commands, also exposed through the noninteractive CLI."""

import shlex
import time
from pathlib import Path

from . import engine, skills, lead_actions, lead_chat, features, planning
from .store import Store, dumps
from .inbox import activity_actions, pending_item, option_value, question_preview, route_project_reply

HELP = """Describe work in the lead chat, or use:
/bootstrap                 install find-skills using npx skills add
/setup                     install designer, frontend and QA skill presets
/skills                    list installed skills and source paths
/find QUERY                search the skills ecosystem
/install SOURCE NAME       install a skill in the shared collection
/plan REQUEST              lead creates tasks with installed skill assignments
/run REQUEST               plan and automatically dispatch independent tasks
/task SKILL DESCRIPTION    add a task with an explicit skill
/tasks                     show the persistent task ledger
/features                  show features, member tasks, blockers and PRs
/feature-check COMMAND     configure the project's feature check; does not run it
/feature-retry FEATURE_ID  retry integration/publication after resolving a blocker
/dispatch TASK_ID          start a worker in a separate Git worktree
/dispatch all              dispatch all planned independent tasks
/review TASK_ID [SKILL]     independent QA review (default verification-before-completion)
/verify TASK_ID COMMAND    run an explicit check in the worker's worktree
/link TASK_ID PR_URL       attach a pull request to a task
/inbox                     show questions, failed runs and pending reviews
/answer NUMBER TEXT        answer a question and resume its agent
/dismiss NUMBER            dismiss a stale informational inbox item
/report                    ask the lead to assess ledger progress and blockers
/usage                     tokens, estimated cost, runtime and inbox waiting
/recover                   mark dead runners as interrupted
/clear                     clear the Lead view; keep its context and history
/reset                     start fresh Lead context when idle; keep history/tasks
/help                      show this guide
/quit                      close the console; background runs continue

Tab switches Lead chat / agents. Ctrl-N/P selects agents. Ctrl-O toggles overview/chat.
Page Up/Down scrolls the focused pane. Enter sends to the Lead in the terminal. Ctrl-Q exits. /quit also exits.
"""


def execute(store: Store, chat_id: str, line: str) -> str:
    """Execute a command using its own process/thread's Store connection."""
    chat = store.chat(chat_id)
    project = store.one("SELECT * FROM projects WHERE id=?", (chat["project"],))
    root = Path(project["path"])
    if not line.startswith("/"):
        if chat['role'] == 'lead':
            number, matches = route_project_reply(store.db, project['id'], line)
            if number is not None:
                return answer_item(store, chat, number, line)
            if matches:
                return "Which question is this for?\n" + "\n".join(
                    f"#{q['id']} {question_preview(q)} (/answer {q['id']} TEXT)" for q in matches
                ) + "\nNew message to Lead: /run TEXT"
        return lead_chat.submit(store, chat_id, line, "autoplan" if chat["role"] == "lead" else "chat")
    cmd, _, tail = line.partition(" ")
    if cmd == "/help":
        return HELP
    if cmd in ('/clear', '/reset'):
        return lead_chat.clear(store, chat_id, reset=cmd == '/reset')
    if cmd == "/bootstrap":
        return skills.bootstrap()
    if cmd == "/setup":
        results = [skills.bootstrap()]
        for source, name in dict.fromkeys(skills.PRESETS.values()):
            results.append(skills.install(source, name))
        return "\n".join(results)
    if cmd == "/skills":
        return dumps({name: str(path) for name, path in skills.catalog().items()})
    if cmd == "/find":
        if not tail.strip():
            raise ValueError("Usage: /find DOMAIN OR TASK")
        skills.resolve("find-skills")
        return skills.run(["npx", "--yes", "skills", "find", *shlex.split(tail)], root)
    if cmd == "/install":
        args = shlex.split(tail)
        if len(args) != 2:
            raise ValueError("Usage: /install SOURCE SKILL_NAME")
        return skills.install(*args, source_dir=root)
    if cmd in ("/plan", "/run", "/report"):
        lead = store.one("SELECT * FROM chats WHERE project=? AND role='lead'", (chat["project"],))
        prompt = tail if cmd != "/report" else "Assess progress, evidence, blockers and next actions:\n" + dumps(store.tasks(chat["project"]))
        kind = {"/plan": "plan", "/run": "autoplan", "/report": "chat"}[cmd]
        return lead_chat.submit(store, lead["id"], prompt, kind)
    if cmd == "/task":
        skill, _, title = tail.partition(" ")
        if not title.strip():
            raise ValueError("Usage: /task SKILL_NAME DESCRIPTION")
        return "Created " + engine.add_task(store, project["id"], title.strip(), skill)
    if cmd == "/tasks":
        for task in store.tasks(project["id"]):
            if task["status"] == "verified":
                engine.certify(store, task["id"])
        tasks = store.tasks(project["id"])
        return "\n".join(f"{t['id']}  {t['status']:13}  {t['skill']}\n  {t['title']}\n  branch: {t['branch'] or '-'}  PR: {t['pr'] or '-'}"
                         for t in tasks) or "No tasks yet. /plan REQUEST or /task SKILL DESCRIPTION"
    if cmd == '/features':
        rows = store.rows('SELECT * FROM features WHERE project=? ORDER BY created', (project['id'],))
        lines = []
        for feature in rows:
            members = store.rows('SELECT id,title,status FROM tasks WHERE feature=? ORDER BY created', (feature['id'],))
            lines.append(f"{feature['id']}  {feature['status']}  {feature['title']}\n  PR: {feature['pr'] or '-'}"
                         + (f"\n  Blocker: {feature['error']}" if feature['error'] else '')
                         + ''.join(f"\n  {task['id']}  {task['status']}  {task['title']}" for task in members))
        return '\n\n'.join(lines) or 'No features yet. Tell the Lead what you want to build.'
    if cmd == '/feature-check':
        argv = shlex.split(tail)
        features.configure_check(store, project['id'], argv)
        return 'Feature check configured; it has not been run: ' + shlex.join(argv)
    if cmd == '/feature-retry':
        item = store.one('SELECT id FROM features WHERE id=? AND project=?', (tail.strip(), project['id']))
        return features.retry(store, item['id'])
    if cmd == "/dispatch":
        if tail.strip() == "all":
            return f"Tasks queued; {engine.enqueue(store, project['id'])} workers started"
        task = owned_task(store, chat, tail.strip())
        return "Worker chat started: " + engine.dispatch(store, task["id"])
    if cmd == "/review":
        args = shlex.split(tail)
        if len(args) not in (1, 2):
            raise ValueError("Usage: /review TASK_ID [QA_SKILL]")
        owned_task(store, chat, args[0])
        return "Review started: " + engine.review(store, args[0], args[1] if len(args) == 2 else "verification-before-completion")
    if cmd == "/verify":
        args = shlex.split(tail)
        if len(args) < 2:
            raise ValueError("Usage: /verify TASK_ID COMMAND [ARGS]")
        owned_task(store, chat, args[0])
        rc = engine.operator_verify(store, args[0], args[1:])
        engine.pump(store)
        return f"Check recorded: exit {rc}. /review TASK_ID adds independent review."
    if cmd == "/link":
        args = shlex.split(tail)
        if len(args) != 2 or not args[1].startswith("https://"):
            raise ValueError("Usage: /link TASK_ID https://HOST/OWNER/REPO/pull/NUMBER")
        owned_task(store, chat, args[0])
        store.write("UPDATE tasks SET pr=?,updated=? WHERE id=?", (args[1], time.time(), args[0]))
        return "Pull request linked"
    if cmd == "/inbox":
        return dumps(store.rows("""SELECT i.* FROM inbox i JOIN chats c ON c.id=i.chat
            WHERE i.closed IS NULL AND c.project=? ORDER BY i.created""", (project["id"],)))
    if cmd == "/dismiss":
        if not tail.strip().isdigit():
            raise ValueError("Usage: /dismiss INBOX_NUMBER")
        item = store.one("SELECT i.* FROM inbox i JOIN chats c ON c.id=i.chat WHERE i.id=? AND i.closed IS NULL AND c.project=?", (int(tail.strip()), chat["project"]))
        if item.get("category") == "decision" or item["question"].startswith("Review required:") or store.rows("SELECT id FROM lead_questions WHERE inbox_id=? AND status='awaiting_user'", (item["id"],)):
            raise ValueError("This item needs a check/review or a decision; it cannot be dismissed")
        store.write("UPDATE inbox SET closed=? WHERE id=?", (time.time(), item["id"]))
        return "Inbox item dismissed."
    if cmd == "/answer":
        number, _, answer = tail.partition(" ")
        if not number.isdigit() or not answer.strip():
            raise ValueError("Usage: /answer NUMBER ANSWER")
        return answer_item(store, chat, int(number), answer)
    if cmd == "/usage":
        return dumps(store.snapshot()["usage"])
    if cmd == "/recover":
        return f"Recovered {engine.recover(store)} interrupted runners"
    raise ValueError(f"Unknown command: {cmd}. Type /help")


def answer_item(store, chat, number, answer, *, literal=False):
    items = store.rows("SELECT * FROM inbox WHERE id=? AND closed IS NULL", (number,))
    if not items:
        raise ValueError(f"Inbox item #{number} is no longer open")
    item = items[0]
    if store.chat(item["chat"])["project"] != chat["project"]:
        raise ValueError("That inbox item belongs to a different project")
    if item["question"].startswith("Review required:"):
        raise ValueError("Review items require /verify and /review; a chat answer cannot certify work")
    if not answer.strip():
        raise ValueError("An answer is required")
    resolved = None if literal else option_value(item, answer)
    if resolved is not None:
        answer = resolved
    splits = store.rows("""SELECT s.*,r.prompt,r.kind FROM feature_split_decisions s
        JOIN runs r ON r.id=s.run WHERE s.inbox_id=?""", (item["id"],))
    if splits:
        result = planning.answer_split(store, store.chat(item["chat"]), splits[0], answer)
    elif decisions := store.rows("SELECT id FROM lead_questions WHERE inbox_id=?", (item["id"],)):
        result = engine.answer_worker_decision(store, decisions[0]["id"], answer, number)
    else:
        target = store.chat(item["chat"])
        kind = "chat"
        if target["role"] == "lead":
            previous = store.rows("SELECT kind FROM runs WHERE chat=? AND started<=? AND kind NOT LIKE 'mediate:%' ORDER BY started DESC LIMIT 1", (target["id"], item['created']))
            kind = previous[0]["kind"] if previous else "autoplan"
            prompt = 'User response to decision: ' + item['question'] + '\nSelected answer: ' + answer
            result = lead_chat.submit(store, item['chat'], prompt, kind, decision=(number, answer))
        else:
            result = engine.start(store, item["chat"], answer, engine.agent_turn_kind(store, target), inbox_id=number)
        result = "Answer delivered: " + result
    store.message(chat["id"], "desk", f"Answered #{number}: {item['question']}\nRecorded answer: {answer}\n{result}")
    return result


def owned_task(store: Store, chat: dict, id_: str) -> dict:
    task = store.task(id_)
    if task["project"] != chat["project"]:
        raise ValueError("That task belongs to a different project")
    return task


def activity(store, project, chat_id, item_id, action, text):
    chat = store.one("SELECT * FROM chats WHERE project=? AND id=? AND role IN ('worker','reviewer')",
                     (project, chat_id))
    if item_id is None and action == 'direction':
        return lead_chat.submit(store, chat_id, text)
    entry = pending_item(store, project, item_id)
    if entry['recipient'] != chat_id or action not in activity_actions(entry):
        raise ValueError('This action is no longer available for the selected agent')
    if action == 'answer':
        return answer_item(store, chat, item_id, text, literal=True)
    if action == 'dismiss':
        return execute(store, chat_id, f'/dismiss {item_id}')
    if action == 'retry':
        return lead_chat.submit(store, chat_id, text, retry_item=item_id)
    lead = store.one("SELECT * FROM chats WHERE project=? AND role='lead'", (chat['project'],))
    operation = {'action': action, 'task': entry['task']}
    if action == 'repair':
        operation['instructions'] = text.strip() or entry['detail']
    result = lead_actions.execute(store, lead, operation, item_id=item_id)
    if action == 'check':
        engine.pump(store)
    return result
