"""Display context for ledger notices; presentation never changes task state."""

import json


REVIEW_NOTICES = """SELECT i.id, i.created, CASE WHEN c.role='reviewer' THEN c.parent ELSE c.id END AS worker
    FROM inbox i JOIN chats c ON c.id=i.chat WHERE i.closed IS NULL AND i.category='notice' AND
    (i.question LIKE 'Automatic review could not start:%' OR (c.role='reviewer' AND
     (i.question LIKE 'Run failed:%' OR i.question LIKE 'Runner was interrupted.%' OR i.question LIKE 'Could not dispatch%')))"""

PENDING_INBOX = f"""SELECT i.*, n.worker AS review_worker,
    EXISTS (SELECT 1 FROM runs r WHERE r.chat=t.chat AND r.status='running') AS worker_running,
    k.id AS failed_check, EXISTS
    (SELECT 1 FROM reviews r WHERE r.task=t.id AND r.ts>=n.created) AS reviewed_since,
    (EXISTS (SELECT 1 FROM runs r WHERE r.chat=t.chat AND r.status='finished' AND r.started>i.created)
       OR EXISTS (SELECT 1 FROM reviews r WHERE r.task=t.id AND r.ts>i.created)) AS repair_superseded
    FROM inbox i JOIN chats c ON c.id=i.chat
    LEFT JOIN tasks t ON t.chat=CASE WHEN c.role='reviewer' THEN c.parent ELSE c.id END
    LEFT JOIN checks k ON i.question LIKE 'Review required:%' AND k.exit_code!=0 AND k.ts>=i.created
       AND k.id=(SELECT MAX(id) FROM checks WHERE task=t.id)
       AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.chat=t.chat AND r.status='finished' AND r.started>i.created)
    LEFT JOIN ({REVIEW_NOTICES}) n ON n.id=i.id WHERE i.closed IS NULL"""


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
    decisions = {q['inbox_id']: q for q in questions if q['status'] == 'awaiting_user'}
    result = []
    for item in items:
        chat = by_chat.get(item['chat'], {})
        decision = decisions.get(item['id'])
        recipient = decision['worker'] if decision else item['chat']
        source = by_chat.get(recipient, {})
        task = by_worker.get(source.get('parent') if source.get('role') == 'reviewer' else recipient, {})
        text = item['question']
        kind, title = 'notice', 'Message from ' + chat.get('name', 'agent')
        summary = text
        action = 'Inspect the details with the Lead. Dismiss this notice only if it is resolved or outdated.'
        command = f"/dismiss {item['id']}"
        if decision or item.get('category') == 'decision':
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
            if text.startswith('Automatic review could not start:'):
                command = f"/review {task['id']}" if task else '/tasks'
        result.append(dict(item, recipient=recipient, source_role=source.get('role'), kind=kind, title=title, summary=summary[:400], detail=text,
                           context=task.get('title') or chat.get('name', 'Agent'), project=chat.get('project'),
                           action=action, command=command, task=task.get('id'), task_worker=task.get('chat'), task_status=task.get('status'), options=choices(item)))
    return result


def activity_actions(item):
    if item['kind'] == 'decision':
        return ['answer']
    if item['kind'] == 'verification':
        if not item['task'] or item['task_status'] in ('verified', 'running') or item.get('worker_running'):
            return []
        return ['check', 'review', 'repair'] if item.get('failed_check') else ['check', 'review']
    if item.get('category') == 'delivery':
        return ['retry', 'dismiss']
    if item.get('review_worker'):
        if item['task_status'] == 'needs_review' and not item.get('reviewed_since'):
            return ['review', 'dismiss']
        return ['dismiss']
    if item['task_status'] in ('blocked', 'needs_review') and item['kind'] in ('review', 'error') and not item.get('repair_superseded'):
        return ['repair', 'dismiss']
    return ['dismiss']


def pending_item(store, project, item_id):
    item = store.one(PENDING_INBOX + " AND i.id=? AND c.project=?", (item_id, project))
    questions = store.rows("SELECT * FROM lead_questions WHERE inbox_id=?", (item_id,))
    return present([item], store.chats(project), store.tasks(project), questions)[0]


def require_task_action(store, worker, item_id, action):
    item = pending_item(store, store.chat(worker)['project'], item_id)
    if item['task_worker'] != worker or action not in activity_actions(item):
        raise ValueError('This action is no longer pending for the worker')
    return item
