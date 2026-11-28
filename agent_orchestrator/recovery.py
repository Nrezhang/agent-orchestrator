"""Persist bounded infrastructure retries independently of implementation repairs."""

import os
import json
import re
import subprocess
import sys
import time
from pathlib import Path

from .store import dumps, locked

RETRY_LIMIT = 3
RETRY_DELAYS = (5, 15, 45)


def report_blocker(store, chat_id, message, task_id=None):
    lead = store.one("SELECT id FROM chats WHERE project=(SELECT project FROM chats WHERE id=?) AND role='lead'", (chat_id,))
    if not store.rows('SELECT id FROM inbox WHERE chat=? AND question=? AND closed IS NULL', (lead['id'], message)):
        store.question(lead['id'], message, task_id=task_id)


def schedule(store, key, chat, kind, prompt, error, attachments=(), triage_task=None):
    with store.db:
        store.db.execute('''INSERT OR IGNORE INTO workflow_retries(key,chat,kind,prompt,next_at,error,attachments,triage_task)
            VALUES(?,?,?,?,?,?,?,?)''', (key, chat, kind, prompt, time.time() + RETRY_DELAYS[0], error[:2000], dumps(attachments), triage_task))
        row = store.one('SELECT * FROM workflow_retries WHERE key=?', (key,))
        if row['status'] in ('done', 'pending', 'exhausted'):
            return
        limit = 1 if key.startswith('triage:') else RETRY_LIMIT
        exhausted = row['attempts'] >= limit
        store.db.execute('''UPDATE workflow_retries SET status=?,prompt=?,error=?,next_at=? WHERE key=?''',
                         ('exhausted' if exhausted else 'pending', prompt, error[:2000],
                          time.time() + RETRY_DELAYS[min(row['attempts'], len(RETRY_DELAYS) - 1)], key))
    if exhausted and row['status'] != 'exhausted':
        lead = store.one("SELECT id FROM chats WHERE project=(SELECT project FROM chats WHERE id=?) AND role='lead'", (chat,))
        store.question(lead['id'], 'Infrastructure retry budget exhausted. ' + error[:2000])
        from . import lead_actions, features
        source = store.chat(chat)
        if kind.startswith('queue:'):
            queued = store.rows('SELECT chat FROM lead_queue WHERE id=?', (int(kind.split(':', 1)[1]),))
            if queued:
                source = store.chat(queued[0]['chat'])
        worker = source['parent'] if source['role'] == 'reviewer' else source['id']
        tasks = store.rows('SELECT * FROM tasks WHERE chat=?', (worker,))
        if tasks:
            owner = lead_actions._repair_owner(store, tasks[0])
            if owner and not lead_actions._repair_pr_finished(store, tasks[0], owner):
                features.block(store, owner, 'Infrastructure retry budget exhausted. ' + error[:1600])


def schedule_run(store, chat, job, error):
    errors = store.rows("SELECT text FROM messages WHERE chat=? AND role='error' AND ts>=? ORDER BY id DESC LIMIT 5",
                        (chat['id'], job['started']))
    detail = '\n'.join(row['text'] for row in errors)
    stderr = store.root / 'logs' / (job['id'] + '.stderr')
    try:
        detail += '\n' + stderr.read_text(errors='replace')[-4000:]
    except OSError:
        pass
    if not re.search(r'temporar(?:y|ily)|rate.?limit|\b429\b|connection (?:reset|closed)|stream disconnect|timed? out|network', detail, re.I):
        return
    if job['pending_submission']:
        submission = json.loads(job['pending_submission'])
        key = f"queue:{submission['id']}"
        schedule(store, key, submission.get('origin_chat') or chat['id'], 'queue:' + str(submission['id']), '', error)
    else:
        if (job.get('retry_key') or '').startswith('triage:'):
            store.write("UPDATE workflow_retries SET status='done' WHERE key=?", (job['retry_key'],))
        prompt = ('Resume the interrupted task. Inspect the current worktree and prior tool results. '
                  'Verify the outcome of any unconfirmed operation before repeating it.\nOriginal request:\n' + job['prompt'])
        schedule(store, job.get('retry_key') if (job.get('retry_key') or '').startswith('run:') else 'run:' + job['id'], chat['id'], job['kind'], prompt, error,
                 json.loads(job['attachments']), job.get('triage_task'))


def schedule_review(store, chat, task_id, error):
    from . import engine
    try:
        head, source = engine.fingerprint(chat['cwd'])
    except (OSError, ValueError) as exc:
        message = 'Reviewer worktree is unavailable: ' + str(exc)
        store.write("UPDATE tasks SET status='blocked' WHERE id=?", (task_id,))
        store.write('''UPDATE features SET status='blocked',error=? WHERE integration_task=? OR id=(
            SELECT feature FROM tasks WHERE id=?)''', (message[:2000], task_id, task_id))
        report_blocker(store, chat['id'], message, task_id)
        return
    prompt = ('Complete the independent review. Report code defects in findings, informational details in notes, '
              'and use blocked only when required evidence is missing.\n' + engine.review_evidence(store, task_id))
    schedule(store, f'review:{task_id}:{head}:{source}', chat['id'], 'review:' + task_id, prompt, error)


def triage(store, task, findings):
    from . import engine
    try:
        head, source = engine.fingerprint(store.chat(task['chat'])['cwd'])
    except (OSError, ValueError):
        evidence = store.rows("""SELECT revision,fingerprint FROM (
            SELECT revision,fingerprint,ts FROM reviews WHERE task=? UNION ALL
            SELECT revision,fingerprint,ts FROM checks WHERE task=?) ORDER BY ts DESC LIMIT 1""", (task['id'], task['id']))
        head, source = (evidence[0]['revision'], evidence[0]['fingerprint']) if evidence else (task.get('base'), str(task['repair_attempts']))
    lead = store.one("SELECT id FROM chats WHERE project=? AND role='lead'", (task['project'],))
    prompt = ('Autonomously triage this stalled task using its scope and recorded evidence. Return a scoped repair, '
              'check, review or retry operation. Escalate only a concrete user decision. Do not create replacement features.\n'
              + dumps({'task': task['id'], 'scope': task['prompt'], 'findings': findings}))
    schedule(store, f'triage:{task["id"]}:{head}:{source}', lead['id'], 'autoplan', prompt, findings, triage_task=task['id'])


def pump(store):
    from . import engine, features
    with locked(store, 'workflow-retries') as acquired:
        if not acquired:
            return
        for row in store.rows("SELECT * FROM workflow_retries WHERE status='pending'  AND next_at<=? ORDER BY next_at", (time.time(),)):
            try:
                attempt(store, row)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                store.write("UPDATE workflow_retries SET status='exhausted',error=? WHERE key=?", (str(exc)[:2000], row['key']))
                report_blocker(store, row['chat'], 'Workflow recovery cannot access its task: ' + str(exc))


def attempt(store, row):
    from . import engine, features
    chat = store.chat(row['chat'])
    if row['key'].startswith('run:'):
        source = store.rows('SELECT started FROM runs WHERE id=?', (row['key'].split(':', 1)[1],))
        if source and store.rows("""SELECT id FROM runs WHERE chat=? AND started>? AND status='finished'
                AND retry_key IS NULL""", (chat['id'], source[0]['started'])):
            store.write("UPDATE workflow_retries SET status='done' WHERE key=?", (row['key'],))
            return
    target = chat
    if row['kind'].startswith('queue:'):
        queued = store.rows('SELECT chat FROM lead_queue WHERE id=?', (int(row['kind'].split(':', 1)[1]),))
        if not queued:
            store.write("UPDATE workflow_retries SET status='done' WHERE key=?", (row['key'],))
            return
        target = store.chat(queued[0]['chat'])
    tasks = store.rows('SELECT * FROM tasks WHERE chat=?', (target['parent'] if target['role'] == 'reviewer' else target['id'],))
    if tasks:
        from . import lead_actions
        owner = lead_actions._repair_owner(store, tasks[0])
        if lead_actions._repair_pr_finished(store, tasks[0], owner):
            store.write("UPDATE workflow_retries SET status='done' WHERE key=?", (row['key'],))
            return
        worker = tasks[0]['chat']
        if store.rows("""SELECT r.id FROM runs r JOIN chats c ON c.id=r.chat WHERE r.status='running'
                AND (c.id=? OR c.parent=?)""", (worker, worker)):
            return
        if owner and owner['status'] in ('integrating', 'publishing', 'drafting'):
            return
    if store.rows("SELECT id FROM runs WHERE chat=? AND status='running'", (chat['id'],)):
        return
    if row['kind'].startswith('review:'):
        task_id = row['kind'].split(':', 1)[1]
        head, source = engine.fingerprint(chat['cwd'])
        if row['key'] != f'review:{task_id}:{head}:{source}' or engine.certify(store, task_id):
            store.write("UPDATE workflow_retries SET status='done' WHERE key=?", (row['key'],))
            return
        task = store.task(task_id)
        owner = store.rows('SELECT * FROM features WHERE integration_task=?', (task_id,))
        if store.rows("SELECT r.id FROM runs r JOIN chats c ON c.id=r.chat WHERE r.status='running' AND (c.id=? OR c.parent=?)", (task['chat'], task['chat'])):
            return
        if owner:
            if owner[0]['status'] in ('closed', 'merged', 'pr_open'):
                store.write("UPDATE workflow_retries SET status='done' WHERE key=?", (row['key'],))
                return
            if owner[0]['status'] in ('integrating', 'publishing', 'drafting', 'repairing'):
                return
            store.write("UPDATE features SET status='reviewing',error='' WHERE id=?", (owner[0]['id'],))
    limit = 1 if row['key'].startswith('triage:') else RETRY_LIMIT
    with store.db:
        claimed = store.db.execute("""UPDATE workflow_retries SET status='running',attempts=attempts+1
            WHERE key=? AND status='pending' AND attempts<?""", (row['key'], limit)).rowcount
    if not claimed:
        return
    try:
        if row['kind'].startswith('queue:'):
            from . import lead_chat
            lead_chat.retry(store, row['chat'], int(row['kind'].split(':', 1)[1]))
            return
        if row['kind'].startswith('integrate:'):
            fid = row['kind'].split(':', 1)[1]
            with features.locked(store, fid) as held:
                if not held:
                    raise ValueError('Feature integration is active')
                item = features.feature(store, fid)
                head, source = engine.fingerprint(chat['cwd'])
                if row['key'] != f'integrate:{fid}:{head}:{source}' or item['status'] in ('merged', 'closed', 'pr_open'):
                    store.write("UPDATE workflow_retries SET status='done' WHERE key=?", (row['key'],))
                    return
                if features.active_runs(store, item):
                    raise ValueError('Wait for active feature work')
                store.write("UPDATE features SET status='integrating' WHERE id=?", (fid,))
                features.integrate(store, item)
                store.write("UPDATE workflow_retries SET status='done' WHERE key=? AND status='running'", (row['key'],))
            return
        if row['kind'].startswith('draft:'):
            fid = row['kind'].split(':', 1)[1]
            with features.locked(store, fid) as held:
                if not held:
                    raise ValueError('Feature integration is active')
                item = features.feature(store, fid)
                if item['status'] == 'building':
                    if item['integration_task'] and features.active_runs(store, item):
                        raise ValueError('Waiting for active feature work before publishing the draft')
                    store.write("UPDATE features SET status='drafting' WHERE id=?", (fid,))
                    try:
                        features.integrate(store, item, draft=True)
                    finally:
                        store.write("UPDATE features SET status='building' WHERE id=? AND status='drafting'", (fid,))
                store.write("UPDATE workflow_retries SET status='done' WHERE key=?", (row['key'],))
            return
        if row['kind'].startswith('publish:'):
            fid = row['kind'].split(':', 1)[1]
            with features.locked(store, fid) as held:
                if not held:
                    raise ValueError('Feature publication is active')
                item = features.feature(store, fid)
                head, source = engine.fingerprint(chat['cwd'])
                if row['key'] != f'publish:{fid}:{head}:{source}' or item['status'] in ('merged', 'closed', 'pr_open'):
                    store.write("UPDATE workflow_retries SET status='done' WHERE key=?", (row['key'],))
                    return
                store.write("UPDATE features SET status='publishing' WHERE id=?", (fid,))
                try:
                    features.publish(store, item)
                finally:
                    store.write("UPDATE features SET status='blocked' WHERE id=? AND status='publishing'", (fid,))
                store.write("UPDATE workflow_retries SET status='done' WHERE key=?", (row['key'],))
            return
        if row['kind'].startswith('review:'):
            task_id = row['kind'].split(':', 1)[1]
            evidence = store.rows('SELECT * FROM checks WHERE task=? ORDER BY id DESC LIMIT 1', (task_id,))
            current = engine.fingerprint(chat['cwd'])
            if not evidence or (evidence[0]['revision'], evidence[0]['fingerprint']) != current:
                task = store.task(task_id)
                if engine.verify(store, task_id, features.check_command(store, task['project']), reuse=True):
                    from . import lead_actions
                    store.write("UPDATE workflow_retries SET status='done' WHERE key=?", (row['key'],))
                    lead_actions.after_check_failure(store, task_id, 'Configured verification failed during review recovery.')
                    return
            prompt = row['prompt'] + '\n' + engine.review_evidence(store, task_id)
        else:
            prompt = row['prompt']
        engine.start(store, row['chat'], prompt, row['kind'], attachments=json.loads(row['attachments']), retry_key=row['key'], triage_task=row['triage_task'])
    except (OSError, ValueError) as exc:
        if any(message in str(exc) for message in ('Feature integration is active', 'Feature publication is active',
                'Wait for active feature work', 'Wait for the active worker or reviewer',
                'Wait for feature integration or publication', 'Waiting for the active integration',
                'already has a running turn')):
            store.write('UPDATE workflow_retries SET attempts=MAX(0,attempts-1) WHERE key=?', (row['key'],))
        schedule(store, row['key'], row['chat'], row['kind'], row['prompt'], str(exc), json.loads(row['attachments']), row['triage_task'])


def complete(store, chat, kind):
    store.write("UPDATE workflow_retries SET status='done' WHERE chat=? AND kind=? AND status='running'", (chat, kind))


def wake(store):
    env = os.environ.copy()
    env['AGENT_ORCHESTRATOR_HOME'] = str(store.root)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['PYTHONPATH'] = str(Path(__file__).resolve().parent.parent) + os.pathsep + env.get('PYTHONPATH', '')
    subprocess.Popen([sys.executable, '-m', 'agent_orchestrator', '_maintain'],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     env=env, start_new_session=True)


def recover(store):
    with locked(store, 'workflow-retries') as acquired:
        if not acquired:
            return
        store.write("""UPDATE workflow_retries SET status='done' WHERE status='running' AND EXISTS (
            SELECT 1 FROM runs WHERE runs.retry_key=workflow_retries.key AND runs.status='finished')""")
        store.write("""UPDATE workflow_retries SET status=CASE WHEN attempts>=? OR (key LIKE 'triage:%' AND attempts>=1) THEN 'exhausted' ELSE 'pending' END
            WHERE status='running' AND NOT EXISTS (
                SELECT 1 FROM runs WHERE (runs.retry_key=workflow_retries.key OR runs.chat=workflow_retries.chat)
                    AND runs.status='running') AND NOT EXISTS (
                SELECT 1 FROM lead_queue WHERE workflow_retries.kind='queue:' || lead_queue.id AND lead_queue.failure IS NULL)""", (RETRY_LIMIT,))


def sweep(store):
    from . import engine, features
    for item in store.rows("SELECT * FROM features WHERE status IN ('drafting','integrating','publishing')"):
        with features.locked(store, item['id']) as acquired:
            if acquired:
                with store.db:
                    features._recover_operation(store, item['id'])
    for item in store.rows("""SELECT * FROM features WHERE status='blocked' OR
            (status='building' AND EXISTS (SELECT 1 FROM tasks WHERE feature=features.id AND status='blocked'))"""):
        try:
            sweep_feature(store, item)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            message = 'Worktree recovery is blocked: ' + str(exc)
            if item['error'] != message[:2000]:
                features.block(store, item, message)
            lead = store.one("SELECT id FROM chats WHERE project=? AND role='lead'", (item['project'],))
            report_blocker(store, lead['id'], 'Worktree recovery is blocked: ' + str(exc))


def sweep_feature(store, item):
    from . import engine, features
    if features.active_runs(store, item):
        return
    tasks = store.rows("SELECT * FROM tasks WHERE id=? OR (feature=? AND status='blocked')",
                       (item['integration_task'] if item['status'] == 'blocked' else None, item['id']))
    for task in tasks:
        if not task['chat']:
            continue
        related = store.rows("""SELECT key FROM workflow_retries WHERE status IN ('pending','running','exhausted')
            AND (chat=? OR kind=? OR (kind LIKE 'queue:%' AND CAST(substr(kind,7) AS INTEGER) IN
                (SELECT id FROM lead_queue WHERE chat=?)))""", (task['chat'], 'review:' + task['id'], task['chat']))
        if related:
            continue
        if engine.certify(store, task['id']) and task['id'] == item['integration_task']:
            head, source = engine.fingerprint(store.chat(task['chat'])['cwd'])
            schedule(store, f"publish:{item['id']}:{head}:{source}", task['chat'], 'publish:' + item['id'], '', item['error'])
        else:
            if item['status'] == 'building':
                store.write("UPDATE features SET status='blocked',error=? WHERE id=?",
                            ('Implementation task needs recovery: ' + task['title'], item['id']))
            triage(store, task, item['error'] or 'Feature is blocked. Inspect current checks and reviews.')


def delivery_pending(store):
    return bool(store.rows("SELECT key FROM workflow_retries WHERE status='pending'") or store.rows("""
        SELECT f.id FROM features f WHERE f.status='waiting' OR
        (f.status IN ('building','reviewing','drafting','integrating','publishing') AND f.check_command!='[]' AND EXISTS (
            SELECT 1 FROM tasks t WHERE (t.feature=f.id OR t.id=f.integration_task)
                AND t.status IN ('queued','preparing','running','needs_review','verified')))"""))


def maintain(store):
    with locked(store, 'workflow-maintenance') as acquired:
        if not acquired:
            return
        recover(store)
        while store.root.exists():
            from . import engine
            engine.recover(store, wake=False)
            engine.pump(store)
            if not delivery_pending(store):
                return
            time.sleep(5)
