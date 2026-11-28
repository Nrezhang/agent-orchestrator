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
    decisions = {q['inbox_id']: q for q in questions if q['status'] == 'awaiting_user'}
    result = []
    for item in items:
        chat = by_chat.get(item['chat'], {})
        decision = decisions.get(item['id'])
        worker = decision['worker'] if decision else chat.get('parent') if chat.get('role') == 'reviewer' else chat.get('id')
        task = by_worker.get(worker, {})
        text = item['question']
        kind, title = 'notice', 'Message from ' + chat.get('name', 'agent')
        summary = text
        action = 'Inspect the details with the Lead. Dismiss this notice only if it is resolved or outdated.'
        command = f"/dismiss {item['id']}"
        if item.get('answer_queue') is not None and item.get('closed') is None:
            title = 'Reply pending delivery'
            action = 'The saved reply is waiting for Codex.'
            command = ''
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
                           context=task.get('title') or chat.get('name', 'Agent'), project=chat.get('project'),
                           action=action, command=command, task=task.get('id'), options=choices(item)))
    return result
