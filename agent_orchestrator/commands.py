"""Shared console commands, also exposed through the noninteractive CLI."""

import shlex
import time
from pathlib import Path

from . import attachments, engine, skills, lead_chat, features, planning, lead_actions
from .store import Store, dumps, pr_url
from .inbox import choices, route_project_reply, question_preview, option_value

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
/review TASK_ID [SKILL]     independent QA review using the assigned skill unless overridden
/verify TASK_ID COMMAND    run an explicit check in the worker's worktree
/link TASK_ID PR_URL       attach a pull request to a task
/inbox                     show questions, failed runs and pending reviews
/answer NUMBER TEXT        answer a question and resume its agent
/dismiss NUMBER            dismiss a stale informational inbox item
/report                    ask the lead to assess ledger progress and blockers
/usage                     tokens, estimated cost, runtime and inbox waiting
/retry QUEUE_NUMBER        retry a failed message in this Lead chat
/recover                   mark dead runners as interrupted
/clear                     clear the Lead view; keep its context and history
/reset                     start fresh Lead context when idle; keep history/tasks
/help                      show this guide
/quit                      close the console; background runs continue

Tab moves focus. Enter opens a focused agent card. Escape returns to the cards.
Both panes show full replies. Ctrl-R toggles additional activity details.
Page Up/Down scrolls the focused pane. Enter in the editor sends to Lead. Ctrl-Q exits.
"""


def execute(store: Store, chat_id: str, line: str, images=(), *, configuration_ids=None, inbox_id=None, inbox_revision=None) -> str:
    """Execute a command using its own process/thread's Store connection."""
    chat = store.chat(chat_id)
    project = store.one("SELECT * FROM projects WHERE id=?", (chat["project"],))
    root = Path(project["path"])
    if not line.startswith("/"):
        if chat['role'] in ('worker', 'reviewer'):
            waiting = store.rows("SELECT inbox_id,lead FROM lead_questions WHERE worker=? AND status='awaiting_user'", (chat_id,))
            if len(waiting) == 1 and waiting[0]['inbox_id'] is not None:
                return execute(store, waiting[0]['lead'], f"/answer {waiting[0]['inbox_id']} {line}", images)
            if waiting:
                raise ValueError('Choose the pending decision in the Lead decision selector before replying.')
            if chat['role'] == 'reviewer':
                task = store.one('SELECT id FROM tasks WHERE chat=?', (chat['parent'],))
                return lead_chat.submit(store, chat_id, line, 'review:' + task['id'], images)
        if chat['role'] == 'lead' and line.strip() and not images:
            number, candidates = route_project_reply(store.db, project['id'], line)
            if number is not None:
                item = store.one('SELECT * FROM inbox WHERE id=? AND closed IS NULL', (number,))
                answer = option_value(item, line)
                if answer is not None:
                    index = next(i for i, option in enumerate(choices(item), 1) if option['value'] == answer)
                    return execute(store, chat_id, f'/answer {number} {index}')
                return execute(store, chat_id, f'/answer {number} {line}')
            if candidates:
                destinations = '\n'.join(f"{question_preview(item)}\n/answer {item['id']} {line}" for item in candidates)
                raise ValueError('Choose the question to answer with the decision selector or one of these commands.\n' + destinations)
        return lead_chat.submit(store, chat_id, line, "autoplan" if chat["role"] == "lead" else "chat", images)
    cmd, _, tail = line.partition(" ")
    if images and cmd not in ("/plan", "/run", "/report", "/answer"):
        raise ValueError("Remove the images before running this command")
    if cmd == "/retry":
        if not tail.strip().isdigit():
            raise ValueError("Usage: /retry QUEUE_NUMBER")
        return lead_chat.retry(store, chat_id, int(tail))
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
        return lead_chat.submit(store, lead["id"], prompt, kind, images)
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
        features.configure_check(store, project['id'], argv, configuration_ids=configuration_ids)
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
        skill = args[1] if len(args) == 2 else lead_actions.review_skill(store, args[0])
        return "Review started: " + engine.review(store, args[0], skill, inbox_id=inbox_id, inbox_revision=inbox_revision)
    if cmd == "/verify":
        args = shlex.split(tail)
        if len(args) < 2:
            raise ValueError("Usage: /verify TASK_ID COMMAND [ARGS]")
        owned_task(store, chat, args[0])
        rc = engine.operator_verify(store, args[0], args[1:], inbox_id=inbox_id, inbox_revision=inbox_revision)
        engine.pump(store)
        return f"Check recorded: exit {rc}. /review TASK_ID adds independent review."
    if cmd == "/link":
        args = shlex.split(tail)
        if len(args) != 2 or not args[1].lower().startswith("https://"):
            raise ValueError("Usage: /link TASK_ID https://HOST/OWNER/REPO/pull/NUMBER")
        owned_task(store, chat, args[0])
        store.write("UPDATE tasks SET pr=?,updated=? WHERE id=?", (pr_url(args[1]) or args[1], time.time(), args[0]))
        return "Pull request linked"
    if cmd == "/inbox":
        return dumps(store.rows("""SELECT i.* FROM inbox i JOIN chats c ON c.id=i.chat
            WHERE i.closed IS NULL AND c.project=? ORDER BY i.created""", (project["id"],)))
    if cmd == "/dismiss":
        if not tail.strip().isdigit():
            raise ValueError("Usage: /dismiss INBOX_NUMBER")
        number = int(tail.strip())
        if configuration_ids is not None:
            with features.locked_check_settings(store, project['id'], configuration_ids) as settings:
                if number != configuration_ids[0] or not features.valid_check(settings.get(project['id'])):
                    raise ValueError('This item changed. Return to Inbox for current actions.')
                for member in configuration_ids:
                    dismiss_notice(store, project['id'], member)
            return "Configuration notices dismissed."
        with store.db:
            store.db.execute('BEGIN IMMEDIATE')
            dismiss_notice(store, project['id'], number)
        return "Inbox item dismissed."
    if cmd == "/answer":
        number, _, answer = tail.partition(" ")
        if not number.isdigit() or not (answer.strip() or images):
            raise ValueError("Usage: /answer NUMBER ANSWER")
        item = store.one("SELECT * FROM inbox WHERE id=? AND closed IS NULL", (int(number),))
        if store.chat(item["chat"])["project"] != chat["project"]:
            raise ValueError("That inbox item belongs to a different project")
        if item.get('retry_queue') is not None:
            raise ValueError(f"Did you mean /retry {item['retry_queue']} to resend the saved reply to its original recipient?")
        if item["question"].startswith("Review required:"):
            raise ValueError("Review items require /verify and /review; a chat answer cannot certify work")
        options = choices(item)
        if answer.strip().isdigit() and 1 <= int(answer.strip()) <= len(options):
            answer = options[int(answer.strip()) - 1]['value']
        else:
            answer = next((option['value'] for option in options if option['label'] == answer.strip()), answer)
        splits = store.rows("""SELECT s.*,r.prompt,r.kind FROM feature_split_decisions s
            JOIN runs r ON r.id=s.run WHERE s.inbox_id=?""", (item["id"],))
        if splits:
            if images:
                raise ValueError("Remove the images before choosing a feature split")
            return planning.answer_split(store, store.chat(item["chat"]), splits[0], answer)
        decisions = store.rows("SELECT id,status,lead FROM lead_questions WHERE inbox_id=?", (item["id"],))
        if decisions:
            if decisions[0]['status'] != 'awaiting_user' or decisions[0]['lead'] != chat_id:
                raise ValueError('Check the original decision in the Lead chat before replying.')
            with attachments.stage(store, images) as refs:
                return engine.answer_worker_decision(store, decisions[0]["id"], answer, refs)
        target = store.chat(item["chat"])
        kind = "chat"
        if target["role"] == "lead":
            previous = store.rows("SELECT kind FROM runs WHERE chat=? AND kind NOT LIKE 'mediate:%' ORDER BY started DESC LIMIT 1", (target["id"],))
            kind = previous[0]["kind"] if previous else "autoplan"
            prompt = 'User response to decision: ' + item['question'] + '\nSelected answer: ' + answer
            result = lead_chat.submit(store, item['chat'], prompt, kind, images, item['id'], answer)
            return 'Answer delivered: ' + result
        result = lead_chat.submit(store, item["chat"], answer, kind, images, item["id"], answer, origin_chat=chat_id)
        return "Answer delivered: " + result
    if cmd == "/usage":
        return dumps(store.snapshot()["usage"])
    if cmd == "/recover":
        return f"Recovered {engine.recover(store)} interrupted runners"
    raise ValueError(f"Unknown command: {cmd}. Type /help")


def owned_task(store: Store, chat: dict, id_: str) -> dict:
    task = store.task(id_)
    if task["project"] != chat["project"]:
        raise ValueError("That task belongs to a different project")
    return task


def dismiss_notice(store, project_id, number):
    item = store.one("SELECT i.* FROM inbox i JOIN chats c ON c.id=i.chat WHERE i.id=? AND i.closed IS NULL AND c.project=?", (number, project_id))
    if item.get("answer_queue") is not None or item.get("category") == "decision" or item["question"].startswith("Review required:") or store.rows("SELECT id FROM lead_questions WHERE inbox_id=?", (item["id"],)):
        raise ValueError("This item needs a check/review or a decision; it cannot be dismissed")
    store.db.execute("UPDATE inbox SET closed=? WHERE id=?", (time.time(), item["id"]))
