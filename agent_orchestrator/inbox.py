"""Display context for ledger notices; presentation never changes task state."""

import json


def choices(item):
    try:
        values = item.get('options', [])
        values = json.loads(values) if isinstance(values, str) else values
    except (ValueError, TypeError):
        return []
    if not isinstance(values, list):
        return []
    return [dict(label=value, value=value) if isinstance(value, str) else value for value in values
            if isinstance(value, str) or isinstance(value, dict)
            and isinstance(value.get('label'), str) and isinstance(value.get('value'), str)]


def present(items, chats, tasks, questions):
    by_chat = {chat['id']: chat for chat in chats}
    by_worker = {task['chat']: task for task in tasks if task.get('chat')}
    decisions = {q['inbox_id']: q for q in questions if q['inbox_id'] is not None}
    result = []
    for item in items:
        chat = by_chat.get(item['chat'], {})
        decision = decisions.get(item['id'])
        source = by_chat.get(decision['worker'], {}) if decision else chat
        worker = source.get('parent') if source.get('role') == 'reviewer' else source.get('id')
        task = by_worker.get(worker, {})
        text = item['question']
        kind, title = 'notice', 'Message from ' + chat.get('name', 'agent')
        summary = text
        action = 'Inspect the details with the Lead. Dismiss this notice only if it is resolved or outdated.'
        command = f"/dismiss {item['id']}"
        if item.get('answer_queue') is not None and item.get('closed') is None:
            kind = 'response'
            title = 'Reply pending delivery'
            action = 'The saved reply is waiting for Codex.'
            command = ''
        elif decision and decision['status'] != 'awaiting_user':
            kind, title = 'response', 'Decision response received'
            action, command = 'Follow the responding agent’s progress.', '/tasks'
        elif decision or item.get('category') == 'decision':
            kind, title = 'decision', 'Your decision is needed'
            action = 'Reply in the Lead chat to resume the waiting agent.'
            command = f"/answer {item['id']} YOUR RESPONSE"
        elif text.startswith('Review required:'):
            kind, title = 'verification', 'Check required before accepting work'
            summary = 'The worker finished. Completion still needs a passing check and an independent review of the current code.'
            action = 'Run the appropriate project check in the Lead chat. Inspect review results before accepting this task.'
            command = f"/verify {task['id']} YOUR_CHECK_COMMAND" if task else '/tasks'
        elif text.startswith('QA found issues:'):
            kind, title = 'review', 'QA found changes to make'
            summary = text.removeprefix('QA found issues: ')
            action = 'Read the findings and arrange a worker correction, then run checks and request a new review.'
            command = f"/review {task['id']}" if task else '/tasks'
        elif text.startswith(('Run failed:', 'Could not dispatch', 'Runner was interrupted.', 'Automatic review could not start:')):
            kind, title = 'error', 'Run needs attention'
            summary = text.splitlines()[0]
            action = 'Inspect the error details and resolve the cause before retrying. This is a run notice, not a product decision.'
            command = f"/answer {item['id']} RETRY INSTRUCTIONS"
            if item.get('retry_queue') is not None:
                action = 'Resolve the error, then resend the saved message and attachments in the original Lead chat.'
                command = f"/retry {item['retry_queue']}"
            elif text.startswith('Automatic review could not start:'):
                command = f"/review {task['id']}" if task else '/tasks'
        result.append(dict(item, kind=kind, title=title, summary=summary[:400], detail=text,
                           context=task.get('title') or source.get('name', 'Agent'), project=chat.get('project'),
                           action=action, command=command, task=task.get('id'), options=[] if kind == 'response' else choices(item)))
    return result


CHECK_NOTICE_PREFIX = 'Checks need configuration or attention for '


def configuration_notice(q):
    # Older ledgers stored configuration errors only in the notice text.
    suffixes = (": Configure this project's check in Lead with /feature-check COMMAND [ARGS]",
                ": Project check must be a nonempty argument list in checks.json")
    return q.get('category') == 'check_configuration' or (
        q['kind'] == 'notice' and q['detail'].startswith(CHECK_NOTICE_PREFIX) and q['detail'].endswith(suffixes))


def terminal_items(notices, tasks, chats, project, configured, settings_error=None):
    """Build project-scoped actions from recorded IDs and the current worker state."""
    tasks = {t['id']: t for t in tasks if t['project'] == project}
    chats = {c['id']: c for c in chats if c['project'] == project}
    items, missing = [], []
    for q in notices:
        if q['project'] != project:
            continue
        detail = q['detail']
        if configuration_notice(q):
            task = tasks.get(q.get('task_id'), {})
            title = detail.removeprefix(CHECK_NOTICE_PREFIX).rsplit(': ', 1)[0]
            missing.append((q['id'], task.get('id'), task.get('title', title)))
            continue
        task = tasks.get(q.get('task_id') or q['task'], {})
        worker = chats.get(task.get('chat'), {})
        kind = q['kind']
        title = q['title']
        actions = []
        activity_chat = None
        if kind == 'decision':
            actions.append('answer')
        elif worker.get('status') == 'running':
            activity_chat = worker['id']
        elif kind in ('review', 'verification') or detail.startswith('Automatic review could not start:'):
            if task.get('status') == 'needs_review' and worker:
                actions.append('check')
                if not any(c['parent'] == worker['id'] and c['status'] == 'running' for c in chats.values()):
                    actions.append('review')
        if kind == 'notice' and ('still needs corrections after ' in detail or
                                 detail.startswith(('Could not resume ', CHECK_NOTICE_PREFIX, 'Workflow follow-up needs attention:'))):
            kind, title = 'error', 'Blocker needs attention'
        if q.get('retry_queue') is not None:
            actions.append('retry')
        if kind == 'error' and not activity_chat:
            activity_chat = q['chat']
        if activity_chat:
            actions.append('activity')
        if kind not in ('verification', 'decision', 'response'):
            actions.append('dismiss')
        findings = q.get('findings')
        if kind == 'review' and findings:
            values = json.loads(findings)
            if values:
                detail = '\n\n'.join(f'Finding {i}\n' + (
                    '\n'.join(f'{key}: {value}' for key, value in f.items()) if isinstance(f, dict)
                    else str(f)) for i, f in enumerate(values, 1))
        context = task.get('title') or q['context']
        if kind == 'review' and worker.get('status') == 'running':
            context = f"{worker['name']} ({worker['id']})"
            title = 'Repair in progress'
            detail = f"Repair in progress by {worker['name']} ({worker['id']}).\n\n" + detail
        items.append(dict(id=q['id'], project=project, chat=q['chat'], task=task.get('id'),
                          activity_chat=activity_chat, retry_queue=q.get('retry_queue'), kind=kind, title=title,
                          context=context, detail=detail, actions=actions))
    if missing:
        affected = dict.fromkeys(f'{title} ({tid})' if tid else title for _, tid, title in missing)
        kind, title, actions = ('notice', 'Project check configured', ['dismiss']) if configured else (
            'configuration', 'Project check needed', ['configure'])
        detail = '\n'.join(affected)
        if settings_error:
            kind, title, actions = 'configuration', 'Repair checks.json', []
            detail = settings_error + '\n\nAffected tasks\n' + detail
        items.append(dict(id=missing[0][0], project=project, chat=None, task=None, activity_chat=None,
                          kind=kind, title=title, context='Affected tasks', detail=detail,
                          members=[n for n, _, _ in missing], actions=actions))
    rank = {'decision': 0, 'configuration': 1, 'error': 1, 'review': 2, 'verification': 3}
    return sorted(items, key=lambda item: rank.get(item['kind'], 4))


def task_revision(db, task_id):
    """Identify the worker completion and review that an Inbox action applies to."""
    row = db.execute("""SELECT t.chat,
        (SELECT id FROM runs WHERE chat=t.chat ORDER BY rowid DESC LIMIT 1),
        (SELECT MAX(id) FROM reviews WHERE task=t.id)
        FROM tasks t WHERE t.id=?""", (task_id,)).fetchone()
    return tuple(row) if row else None


def require_task_action(store, number, task_id, action, expected_revision=None):
    """Recheck the same action offered by the terminal using the caller's ledger transaction."""
    task = store.task(task_id)
    chats = store.chats(task['project'])
    items = store.rows('SELECT * FROM inbox WHERE id=? AND closed IS NULL', (number,))
    questions = store.rows('SELECT * FROM lead_questions WHERE inbox_id=?', (number,))
    notices = present(items, chats, [task], questions)
    for item in terminal_items(notices, [task], chats, task['project'], configured=False):
        if item['task'] == task_id and action in item['actions']:
            current = task_revision(store.db, task_id)
            if expected_revision is None or expected_revision == current:
                return current
    raise ValueError('This item changed. Return to Inbox for current actions.')


def require_configuration_group(store, project, numbers):
    chats = store.chats(project)
    rows = store.rows("""SELECT i.* FROM inbox i JOIN chats c ON c.id=i.chat
                         WHERE c.project=? AND i.closed IS NULL ORDER BY i.created,i.id""", (project,))
    notices = present(rows, chats, [], store.rows('SELECT * FROM lead_questions WHERE inbox_id IS NOT NULL'))
    if not numbers or [q['id'] for q in notices if configuration_notice(q)] != numbers:
        raise ValueError('This item changed. Return to Inbox for current actions.')
