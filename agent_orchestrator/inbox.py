"""Display context for ledger notices; presentation never changes task state."""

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


def choice_wording(text):
    reply = ' '.join(text.casefold().split())
    return re.sub(r'^(?:yes|yeah|yep|please),? ', '', reply.rstrip('.!')).removesuffix(' please')


def preference_value(wording):
    return re.sub(r"^(?:use|i prefer|i choose|let['’]s go with) ", '', wording)


def option_value(item, text):
    """Resolve a whole response, never approve from a keyword inside a request."""
    options = choices(item)
    reply = ' '.join(text.casefold().split())
    for index, option in enumerate(options, 1):
        if str(index) == reply.lstrip('0'):
            return option['value']
    wording = choice_wording(text)
    for label in (text.strip().casefold(), wording, preference_value(wording)):
        for option in options:
            if label == option['label'].casefold():
                return option['value']
    for option in options:
        if text.strip().casefold() == option['value'].casefold():
            return option['value']
    for option in options:
        if option['value'] == 'Approve this split' and re.fullmatch(
                r'yes|(?:separate|seperate|sepereate|split)(?: feature)? (?:prs|pull requests)', wording):
            return option['value']
    return None


def question_preview(item):
    return ' '.join(item['question'].split())[:120]


def route_project_reply(db, project, text):
    rows = db.execute("""SELECT i.* FROM inbox i JOIN chats c ON c.id=i.chat
        LEFT JOIN lead_questions q ON q.inbox_id=i.id
        WHERE c.project=? AND i.closed IS NULL AND i.answer_queue IS NULL AND i.question NOT LIKE 'Review required:%'
        AND (q.status='awaiting_user' OR (q.id IS NULL AND i.category='decision'))
        ORDER BY i.id""", (project,))
    return route_reply([dict(row) for row in rows], text)


def value_topic(value):
    """Recognize complete values whose type identifies a question's subject."""
    if re.fullmatch(r'main|master|trunk|develop|[\w-]+(?:/[\w.-]+)+', value):
        return r'\b(?:branch|path)\b'
    if re.fullmatch(r'postgres(?:ql)?|sqlite|mysql|mariadb|mongodb|redis|duckdb', value):
        return r'\bdatabase\b'
    if re.fullmatch(r'(?:(?:light|dark|deep|pale|midnight|navy|sky|forest|olive|bright)[ -])?'
                    r'(?:blue|green|red|yellow|orange|purple|pink|black|white|gr[ae]y|brown|teal)|'
                    r'#[0-9a-f]{3}(?:[0-9a-f]{3})?', value):
        return r'\bcolou?r\b'
    return None


def question_subject(item):
    question = item['question'].splitlines()[0].casefold()
    match = re.match(r'(?:what|which) (.+?)(?: (?:should|can|will|do|does|would|is|are)\b|\?$)', question)
    return match[1].split()[-1] if match else ''


DIRECT_REQUEST = re.compile(
    r'^(?:please[, ]+)?(?:also|can you|could you|would you|i need you to|new request|new message|what|how|why|when)\b', re.I)


def route_reply(items, text):
    """Return a bound decision ID or a list of questions needing clarification."""
    number, candidates = match_reply(items, text)
    if not text.strip() or DIRECT_REQUEST.match(text.strip()):
        return number, candidates
    # A requested piece of prose can itself read like a complete work request.
    prose = [item for item in items if requests_wording(item)]
    if prose:
        return None, [item for item in items if item in prose or item in candidates or item['id'] == number]
    return number, candidates


def requests_wording(item):
    if choices(item):
        return False
    field = r'(?:title|heading|headline|caption|description|summary|message|wording|text|label)'
    question = item['question'].splitlines()[0].casefold()
    return bool(re.fullmatch(field, question_subject(item)) or re.match(
        rf'^(?:what (?:should|will|would) .+?\b{field} (?:to )?(?:be|say|read)|'
        rf'(?:what is|provide|enter|specify) (?:the |a |an )?(?:[\w-]+ )*{field})[?.!]?$', question))


def match_reply(items, text):
    if not items:
        return None, []
    reply = text.strip().casefold()
    confirmation = re.fullmatch(r'(?:yes|yeah|yep|no|nope|sure|ok(?:ay)?|go ahead)[.!]?', reply)
    if confirmation and len(items) > 1:
        return None, items
    exact = [item for item in items if option_value(item, text) is not None]
    open_ended = [item for item in items if not choices(item) and re.match(
        r'(?:what|which|where|when|who|how|choose|name|specify|describe)\b', item['question'], re.I)]
    unclassified = [item for item in open_ended if question_subject(item) not in
                    ('branch', 'path', 'database', 'color', 'colour')]
    if reply.isdecimal():
        numeric = [item for item in items if item in exact or re.search(
            r'\b(?:how (?:many|much|long)|what (?:number|count|quantity|limit)|(?:what|which) (?:\w+ )?version)\b',
            item['question'].splitlines()[0], re.I)]
        if numeric:
            candidates = [item for item in items if item in numeric or item in open_ended
                          and question_subject(item) not in ('color', 'colour', 'database')]
            return (candidates[0]['id'], []) if len(candidates) == 1 else (None, candidates)
    wording = preference_value(choice_wording(text))
    if wording and not reply.isdecimal() and not confirmation:
        phrase = re.escape(wording)
        mentioned = [item for item in items if re.search(rf'(?<!\w){phrase}(?!\w)', item['question'], re.I)]
        if exact or mentioned:
            topic = value_topic(wording)
            subjects = {question_subject(item) for item in exact + mentioned} - {''}
            # Unknown subjects on either side cannot rule out another destination.
            possible = [item for item in open_ended if item in unclassified or (not subjects and not topic) or
                        question_subject(item) in subjects or
                        (topic and re.search(topic, question_subject(item) or item['question'], re.I))]
            plausible = [item for item in items if item in exact or item in possible or item in mentioned]
            if len(plausible) > 1:
                return None, plausible
    if exact:
        return (exact[0]['id'], []) if len(exact) == 1 else (None, exact)
    if not reply or reply.endswith('?'):
        return None, []
    if DIRECT_REQUEST.match(reply):
        return None, []
    action = re.match(r'^(?:please )?(add|build|implement|create|document|delete|remove|fix|show|report|check|run|'
                      r'review|list|explain|update|write|refactor|investigate|improve|translate)\b', reply)
    if action:
        # Match the requested action and its object before treating an instruction as an answer.
        verb = action.group(1)
        candidates = []
        subject = reply[action.end():].strip()
        for item in items:
            question = item['question'].splitlines()[0].casefold()
            noun = question_subject(item)
            if not noun or not re.search(rf'\b{verb}\?$', question) or re.search(r"\b(?:not|never|avoid)\b|n't\b", question):
                continue
            if subject and ((verb == 'run' and noun == 'command') or re.search(rf'\b{re.escape(noun)}\b', subject)):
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
    subject = reply[preference.end():].strip(' ,.!') if preference else reply.rstrip('.!')
    value, purpose, _ = subject.partition(' to ')
    topic = value_topic(value)
    typed = [item for item in open_ended if topic and re.search(topic, question_subject(item) or item['question'], re.I)]
    if preference or typed:
        named = [item for item in related if subject and re.search(
            rf'(?<!\w){re.escape(subject)}(?!\w)', item['question'].splitlines()[0], re.I)]
        requested = [item for item in open_ended if preference and preference.group() == 'use' and re.match(
            r'(?:which|what) .+\buse\?$', item['question'].splitlines()[0], re.I)]
        candidates = [item for item in items if item in named or item in requested or item in typed
                      or (typed and item in unclassified)]
        if candidates:
            if len(candidates) == 1 and (named or (typed and not purpose)):
                return candidates[0]['id'], []
            return None, candidates
        if preference.group() in ('keep', 'use'):
            return None, []
        return None, related or items
    if not related and re.fullmatch(r'(?:that one|the first one|go ahead|maybe|either|not sure|\d+)[.!]?', reply):
        return None, items
    if not related and not topic:
        return None, open_ended
    return None, related
