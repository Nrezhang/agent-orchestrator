"""Validated Lead operations on existing work; never execute model-provided commands."""

from __future__ import annotations

import time

from .store import dumps

MAX_AUTOMATIC_REPAIRS = 2


def context(store, project_id: str) -> str:
    features = store.rows("SELECT id,title,status,pr,error FROM features WHERE project=? ORDER BY created", (project_id,))
    tasks = store.rows("SELECT id,title,status,feature,repair_attempts FROM tasks WHERE project=? ORDER BY created", (project_id,))
    checks = store.rows("""SELECT c.task,c.exit_code FROM checks c JOIN tasks t ON t.id=c.task
        WHERE t.project=? AND c.id=(SELECT MAX(id) FROM checks WHERE task=c.task)""", (project_id,))
    reviews = store.rows("""SELECT r.task,r.verdict FROM reviews r JOIN tasks t ON t.id=r.task
        WHERE t.project=? AND r.id=(SELECT MAX(id) FROM reviews WHERE task=r.task)""", (project_id,))
    notices = store.rows("""SELECT i.id,i.question,i.category FROM inbox i JOIN chats c ON c.id=i.chat
        WHERE c.project=? AND i.closed IS NULL ORDER BY i.created""", (project_id,))
    return dumps({"features": features, "tasks": tasks, "checks": checks, "reviews": reviews, "inbox": notices})


def _question(store, lead, operation, candidates, noun):
    question = (f"Which {noun} should I {operation['action']}? "
                "Choose one below, or describe a different scope.")
    if operation.get('instructions'):
        question += '\nRequested change: ' + operation['instructions']
    number = store.question(lead['id'], question, category='decision',
                            options=[{'label': row['title'], 'value': row['id']} for row in candidates])
    return f"Choose the {noun} for this request (decision {number})."


def execute(store, lead: dict, operation: dict) -> str:
    from . import engine, features

    if lead.get('role') != 'lead':
        raise ValueError('Only the Lead can request workflow operations')
    if not isinstance(operation, dict) or set(operation) - {'action', 'feature', 'task', 'instructions'}:
        raise ValueError('Workflow operations accept action, feature, task and repair instructions only')
    action = operation.get('action')
    if action not in ('status', 'repair', 'check', 'review', 'retry'):
        raise ValueError('Unknown workflow operation')
    for key in ('feature', 'task', 'instructions'):
        if key in operation and (not isinstance(operation[key], str) or not operation[key].strip()):
            raise ValueError(f'Operation {key} must be nonempty text')
    if len(operation.get('instructions', '')) > 16000:
        raise ValueError('Repair instructions are too long')
    feature = None
    if operation.get('feature'):
        feature = store.one('SELECT * FROM features WHERE id=? AND project=?', (operation['feature'], lead['project']))
    task = None
    if operation.get('task'):
        task = store.one('SELECT * FROM tasks WHERE id=? AND project=?', (operation['task'], lead['project']))
        if feature and task['feature'] != feature['id'] and feature.get('integration_task') != task['id']:
            raise ValueError('That task does not belong to the selected feature')
    if action == 'status':
        if task:
            return f"{task['title']}: {task['status']}."
        if feature:
            tasks = store.rows('SELECT title,status FROM tasks WHERE feature=? ORDER BY created', (feature['id'],))
            return f"{feature['title']}: {feature['status']}." + (f" PR: {feature['pr']}" if feature.get('pr') else '') + (f"\nNeeds attention: {feature['error']}" if feature.get('error') else '') + ''.join(
                f"\n• {row['title']}: {row['status']}" for row in tasks)
        rows = store.rows('SELECT title,status,pr,error FROM features WHERE project=? ORDER BY created', (lead['project'],))
        return '\n'.join(f"{row['title']}: {row['status']}" + (f" · {row['pr']}" if row.get('pr') else '') +
                         (f" · {row['error']}" if row.get('error') else '') for row in rows) or 'No features have been planned yet.'
    if not feature and not task:
        candidates = store.rows("SELECT * FROM features WHERE project=? AND status NOT IN ('merged','closed','cancelled') ORDER BY created", (lead['project'],))
        if len(candidates) > 1:
            return _question(store, lead, operation, candidates, 'feature')
        if candidates:
            feature = candidates[0]
        else:
            raise ValueError('No feature matches this request; name an existing task or create a feature first')
    if action == 'retry':
        if not feature:
            raise ValueError('Retry requires a feature, not an implementation task')
        features.retry(store, feature['id'])
        return f"Retry requested for {feature['title']}."
    if not task:
        if feature.get('integration_task'):
            task = store.task(feature['integration_task'])
    if not task:
        candidates = store.rows('SELECT * FROM tasks WHERE feature=? ORDER BY created', (feature['id'],))
        if len(candidates) != 1:
            if not candidates:
                raise ValueError('This feature has no implementation tasks yet')
            return _question(store, lead, dict(operation, feature=feature['id']), candidates, 'task')
        task = candidates[0]
    if not task.get('chat'):
        raise ValueError('Dispatch the task before requesting checks, repairs or review')
    if action == 'repair':
        return _repair(store, task, operation.get('instructions', 'Address the latest check and review findings.'), automatic=False)
    if action == 'check':
        code = engine.operator_verify(store, task['id'], features.check_command(store, lead['project']))
        return f"Check for {task['title']} {'passed' if code == 0 else f'failed (exit {code})'}."
    engine.review(store, task['id'], review_skill(store, task['id']))
    return f"Independent review started for {task['title']}."


def review_skill(store, task_id):
    return store.one("""SELECT COALESCE(integration.review_skill, a.skill, owner.review_skill,
                                        'verification-before-completion') AS skill
        FROM tasks t LEFT JOIN features integration ON integration.integration_task=t.id
        LEFT JOIN automatic_reviews a ON a.task=t.id
        LEFT JOIN features owner ON owner.id=t.feature WHERE t.id=?""", (task_id,))['skill']


def _repair(store, task, instructions: str, automatic: bool, feature_locked=False) -> str:
    from . import features

    owner = _repair_owner(store, task)
    if owner and not feature_locked:
        with features.locked(store, owner['id']) as acquired:
            if not acquired:
                raise ValueError('Wait for feature integration or publication before requesting a repair')
            current = store.one('SELECT * FROM features WHERE id=?', (owner['id'],))
            if current['status'] in ('integrating', 'publishing', 'drafting'):
                raise ValueError('Wait for feature integration or publication before requesting a repair')
            return _start_repair(store, task, instructions, automatic)
    return _start_repair(store, task, instructions, automatic)


def _repair_owner(store, task):
    integration = _integration_feature(store, task['id'])
    if integration or not task['feature']:
        return integration
    return store.one("SELECT * FROM features WHERE id=? AND project=?", (task['feature'], task['project']))


def _repair_pr_finished(store, task, owner):
    url = owner['pr'] if owner else task['pr']
    return (owner and owner['status'] in ('closed', 'merged')) or bool(store.rows(
        "SELECT 1 FROM pull_requests WHERE url=pr_url(?) AND state IN ('CLOSED','MERGED')", (url,)))


def _start_repair(store, task, instructions: str, automatic: bool) -> str:
    from . import engine

    if store.rows("""SELECT r.id FROM runs r JOIN chats c ON c.id=r.chat
            WHERE r.status='running' AND (c.id=? OR c.parent=?)""", (task['chat'], task['chat'])):
        if automatic:
            return ''
        raise ValueError('Wait for the task worker and reviewers before requesting a repair')
    store.db.execute("BEGIN IMMEDIATE")
    with store.db:
        owner = _repair_owner(store, task)
        if _repair_pr_finished(store, task, owner):
            if automatic:
                return ''
            raise ValueError('This PR is closed or merged. Start a new feature for further work.')
        if automatic:
            claimed = store.db.execute("""UPDATE tasks SET status='blocked',repair_attempts=repair_attempts+1
                WHERE id=? AND status='needs_review' AND repair_attempts<?""", (task['id'], MAX_AUTOMATIC_REPAIRS)).rowcount
            if not claimed:
                return ''
        integration = owner and owner['integration_task'] == task['id']
        if owner:
            store.db.execute("UPDATE features SET status=?,error='',updated=? WHERE id=?",
                             ('repairing' if integration else 'building', time.time(), owner['id']))
    prompt = ('Correct this task in its existing worktree. Keep its original scope and acceptance criteria.\n'
              f"Task: {task['title']}\nOriginal scope: {task['prompt']}\n"
              f"Acceptance criteria: {task.get('definition_of_done', '')}\nFindings/direction:\n{instructions}")
    if integration:
        prompt += '\nResolve any merge conflicts deliberately, preserve both intended feature changes, and commit the repaired integration before finishing.'
    try:
        engine.start(store, task['chat'], prompt)
    except (OSError, ValueError):
        if owner:
            store.write('UPDATE features SET status=?,error=?,updated=? WHERE id=?',
                        (owner['status'], owner['error'], time.time(), owner['id']))
        raise
    store.write('UPDATE automatic_reviews SET attempted=0 WHERE task=?', (task['id'],))
    return f"Worker resumed for {task['title']}."


def _automatic_repair(store, task, findings: str, integration_locked=False) -> None:
    from . import features

    owner = _repair_owner(store, task)
    if owner and not integration_locked:
        with features.locked(store, owner['id'], wait=True) as acquired:
            if not acquired or store.one('SELECT status FROM features WHERE id=?', (owner['id'],))['status'] in ('integrating', 'publishing', 'drafting'):
                return
            _automatic_repair_locked(store, task, findings)
    else:
        _automatic_repair_locked(store, task, findings)


def _automatic_repair_locked(store, task, findings: str) -> None:
    task = store.task(task['id'])
    if task['status'] != 'needs_review':
        return
    lead = store.one("SELECT * FROM chats WHERE project=? AND role='lead'", (task['project'],))
    owner = _repair_owner(store, task)
    integration = owner and owner['integration_task'] == task['id']
    if task['repair_attempts'] >= MAX_AUTOMATIC_REPAIRS:
        if _repair_pr_finished(store, task, owner):
            return
        store.write("UPDATE tasks SET status='blocked',updated=? WHERE id=?", (time.time(), task['id']))
        if integration:
            store.write("UPDATE features SET status='blocked',error=?,updated=? WHERE id=?",
                        ('Automatic repair budget exhausted. ' + findings[:1600], time.time(), owner['id']))
        from . import recovery
        recovery.triage(store, task, findings)
        store.question(lead['id'], f"{task['title']} still needs corrections after {MAX_AUTOMATIC_REPAIRS} automatic attempts. "
                       "Inspect the findings and ask the Lead to repair this task with specific direction.\n" + findings, task_id=task['id'])
        return
    try:
        message = _repair(store, task, findings, automatic=True, feature_locked=True)
        if message:
            store.message(lead['id'], 'desk', message + ' Checks and independent review will run again after it finishes.')
    except (OSError, ValueError) as exc:
        if integration:
            store.write("UPDATE features SET status='blocked',error=?,updated=? WHERE id=?", (str(exc), time.time(), owner['id']))
        store.question(lead['id'], f"Could not resume {task['title']}: {exc}", task_id=task['id'])


def _integration_feature(store, task_id):
    rows = store.rows('SELECT * FROM features WHERE integration_task=?', (task_id,))
    return rows[0] if rows else None


def after_worker(store, task_id: str) -> None:
    from . import engine, features

    task = store.task(task_id)
    if task['status'] != 'needs_review':
        return
    integration = _integration_feature(store, task_id)
    if integration:
        try:
            features.retry(store, integration['id'])
        except (OSError, ValueError) as exc:
            features.block(store, integration, exc)
        return
    if not task.get('feature'):
        return
    try:
        argv = features.check_command(store, task['project'])
        code = engine.verify(store, task_id, argv, reuse=True)
    except (OSError, ValueError) as exc:
        lead = store.one("SELECT id FROM chats WHERE project=? AND role='lead'", (task['project'],))
        category = 'check_configuration' if isinstance(exc, features.ProjectCheckConfigurationError) else 'notice'
        store.question(lead['id'], f"Checks need configuration or attention for {task['title']}: {exc}",
                       category=category, task_id=task['id'])
        return
    if code:
        check = store.one('SELECT output FROM checks WHERE task=? ORDER BY id DESC LIMIT 1', (task_id,))
        _automatic_repair(store, task, f"Configured check failed (exit {code}):\n" + check['output'][-12000:])


def after_review(store, task_id: str, findings: list[str]) -> None:
    after_check_failure(store, task_id, 'Independent review findings:\n' + '\n'.join(str(finding) for finding in findings)[-12000:])


def after_check_failure(store, task_id: str, findings, integration_locked=False) -> None:
    task = store.task(task_id)
    if (not task.get('feature') and not _integration_feature(store, task_id)) or task['status'] != 'needs_review':
        return
    text = '\n'.join(str(finding) for finding in findings) if isinstance(findings, list) else str(findings)
    _automatic_repair(store, task, text[-16000:], integration_locked=integration_locked)
    if integration_locked:
        # A failed synchronous integration ends here even when no repair can start.
        store.write("""UPDATE features SET status=COALESCE(
                (SELECT lower(state) FROM pull_requests WHERE url=pr_url(features.pr)
                 AND state IN ('CLOSED','MERGED')), 'blocked'), error=?,updated=?
            WHERE integration_task=? AND status='integrating'""", (text[:2000], time.time(), task_id))
