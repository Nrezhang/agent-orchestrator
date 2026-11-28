"""Presentation and reply matching for project inbox items."""

import json
import re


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
    linked = {q['inbox_id'] for q in questions}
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
        if not text.startswith('Review required:') and (decision or item.get('category') == 'decision'
                and item['id'] not in linked):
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
        result.append(dict(item, kind=kind, title=title, summary=summary[:400], detail=text,
                           context=task.get('title') or chat.get('name', 'Agent'), project=chat.get('project'),
                           action=action, command=command, task=task.get('id'), options=choices(item)))
    return result


def option_value(item, text):
    """Resolve a whole response, never approve from a keyword inside a request."""
    options = choices(item)
    reply = ' '.join(text.casefold().split())
    for index, option in enumerate(options, 1):
        if str(index) == reply.lstrip('0'):
            return option['value']
    for option in options:
        if text.strip().casefold() in (option['label'].casefold(), option['value'].casefold()):
            return option['value']
    wording = re.sub(r'^(?:yes|yeah|yep|please),? ', '', reply.rstrip('.!')).removesuffix(' please')
    for option in options:
        if wording == option['label'].casefold():
            return option['value']
        if option['value'] == 'Approve this split' and re.fullmatch(
                r'yes|(?:separate|seperate|sepereate|split)(?: feature)? (?:prs|pull requests)', wording):
            return option['value']
    return None


def question_preview(item):
    return ' '.join(item['question'].split())[:120]


def route_reply(items, text):
    """Return a bound decision ID or a list of questions needing clarification."""
    if not items:
        return None, []
    reply = text.strip().casefold()
    confirmation = re.fullmatch(r'(?:yes|yeah|yep|no|nope|sure|ok(?:ay)?|go ahead)[.!]?', reply)
    if confirmation and len(items) > 1:
        return None, items
    exact = [item for item in items if option_value(item, text) is not None]
    if exact:
        return (exact[0]['id'], []) if len(exact) == 1 else (None, exact)
    if not reply or reply.endswith('?'):
        return None, []
    if re.match(r'^(?:please[, ]+)?(?:also|can you|could you|would you|i need you to|'
                r'what|how|why|when|new request|new message)\b', reply):
        return None, []
    action = re.match(r'^(?:please )?(add|build|implement|create|document|delete|remove|fix|show|report|check|run|'
                      r'review|list|explain|update|write|refactor|investigate|improve)\b', reply)
    if action:
        # "What should the worker run?" invites an imperative answer.
        verb = action.group(1)
        candidates = []
        for item in items:
            question = item['question'].splitlines()[0].casefold()
            if re.match(r'(?:which|what)\b', question) and (
                    re.search(rf'\b{verb}\?$', question) or
                    verb == 'run' and re.match(r'(?:which|what) (?:test |shell |build )?command\b', question)):
                candidates.append(item)
        return (candidates[0]['id'], []) if len(candidates) == 1 else (None, candidates)
    if confirmation:
        question = items[0]['question'].strip()
        if (not choices(items[0]) and re.match(r'(?:should|can|may|will|would|do|does|is|are)\b', question, re.I)
                and not re.search(r'\bor\b|/|\?\s*\S', question, re.I)):
            return items[0]['id'], []
        return None, items
    words = set(re.findall(r'\w+', reply)) - set('a an the use to or i it for should is in as of by be and we with that please'.split())
    related = [item for item in items if words.intersection(re.findall(r'\w+', item['question'].splitlines()[0].casefold()))]
    # An alternative explicitly named on either side of "or" is a possible answer.
    phrase = re.escape(reply.rstrip('.!'))
    alternatives = [item for item in related if re.search(
        rf'\b{phrase}\s+or\b|\bor\s+{phrase}\b', item['question'].splitlines()[0], re.I)]
    if alternatives:
        return (alternatives[0]['id'], []) if len(alternatives) == 1 else (None, alternatives)
    preference = re.match(r"^(?:i prefer|i choose|let['’]s go with|keep|use|yes|no)\b", reply)
    if preference and len(related) == 1:
        return related[0]['id'], []
    if preference and not related:
        return None, items
    if not related and re.fullmatch(r'(?:that one|the first one|go ahead|maybe|either|not sure|\d+)[.!]?', reply):
        return None, items
    if not related:
        # An answer can introduce entirely new vocabulary. Ask before consuming it.
        related = [item for item in items if not choices(item) and re.match(
            r'(?:what|which|where|when|who|how|choose|name|specify|describe)\b', item['question'], re.I)]
    return None, related
