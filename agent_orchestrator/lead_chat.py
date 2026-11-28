"""Durable human messages and non-destructive conversation controls."""

import json
import time

from . import attachments, engine
from .store import dumps


def submit(store, chat_id, prompt, kind='autoplan', images=(), decision_id=None, decision_answer=None, origin_chat=None):
    if not prompt.strip() and not images:
        raise ValueError('A message is required')
    with attachments.stage(store, images) as refs:
        if decision_id is None and store.chat(chat_id)['role'] != 'lead':
            return 'Started ' + engine.start(store, chat_id, prompt, kind, attachments=refs)
        queued = enqueue(store, chat_id, prompt, kind, refs, decision_id, decision_answer, origin_chat=origin_chat)
    store.message(chat_id, 'desk', 'Message queued for ' + store.chat(chat_id)['name'] + ':\n' + attachments.transcript(prompt, refs))
    return deliver(store, queued)


def enqueue(store, chat, prompt, kind, refs, decision_id, answer, question_id=None, origin_chat=None):
    with store.db:
        queued = store.db.execute("""INSERT INTO lead_queue(chat,prompt,kind,attachments,decision_id,decision_answer,question_id,origin_chat)
            VALUES(?,?,?,?,?,?,?,?)""", (chat, prompt, kind, dumps(refs), decision_id, answer, question_id, origin_chat)).lastrowid
        claim_decision(store, decision_id, chat, queued, question_id)
    return queued


def retry(store, chat_id, queued):
    with store.db:
        changed = store.db.execute("""UPDATE lead_queue SET failure=NULL WHERE id=? AND failure IS NOT NULL
            AND COALESCE(origin_chat,chat)=?""", (queued, chat_id)).rowcount
        if not changed:
            raise ValueError('No failed queued message with that number in this chat')
        item = store.one('SELECT * FROM lead_queue WHERE id=?', (queued,))
        claim_decision(store, item['decision_id'], item['chat'], queued, item['question_id'])
        store.db.execute('UPDATE inbox SET closed=? WHERE retry_queue=? AND closed IS NULL', (time.time(), queued))
    return deliver(store, queued)


def deliver(store, queued):
    started = pump(store, submitting=queued)
    if queued in started:
        return 'Started ' + started[queued]
    remaining = store.rows('SELECT failure FROM lead_queue WHERE id=?', (queued,))
    if remaining:
        if remaining[0]['failure'] is not None:
            raise ValueError(remaining[0]['failure'])
        return 'Message saved. It will be delivered after the current turn.'
    return 'Message recorded. See Lead updates or the inbox for its status.'


def claim_decision(store, decision_id, chat, queued, question_id=None):
    if decision_id is None:
        return
    if question_id is not None:
        route = store.db.execute("""SELECT lead FROM lead_questions WHERE id=? AND inbox_id=? AND worker=?
            AND status='awaiting_user' AND response_run IS NULL""", (question_id, decision_id, chat)).fetchone()
        if route is None:
            raise ValueError('Which decision should receive this reply? Check the original question in the Inbox.')
        chat = route[0]
    claimed = store.db.execute("""UPDATE inbox SET answer_queue=? WHERE id=? AND chat=?
        AND (answer_queue=? OR (closed IS NULL AND answer_queue IS NULL))""",
        (queued, decision_id, chat, queued)).rowcount
    if not claimed:
        raise ValueError('This decision already has a different reply. Check the original decision in the Inbox.')


def close_decision(store, item):
    if item['decision_id'] is None:
        return
    now = time.time()
    closed = store.db.execute("""UPDATE inbox SET answer=?,closed=?,answer_queue=? WHERE id=? AND closed IS NULL
        AND answer_queue=?""",
        (item['decision_answer'], now, item['id'], item['decision_id'], item['id'])).rowcount
    if closed:
        store.db.execute("""UPDATE inbox SET closed=? WHERE closed IS NULL AND retry_queue IN
            (SELECT id FROM lead_queue WHERE decision_id=? AND id!=? AND failure IS NOT NULL)""",
            (now, item['decision_id'], item['id']))


def pump(store, submitting=None):
    started = {}
    submission_error = None
    while True:
        pending = store.rows('''SELECT q.* FROM lead_queue q
            WHERE q.id=(SELECT MIN(id) FROM lead_queue WHERE chat=q.chat AND failure IS NULL)
            AND NOT EXISTS(SELECT 1 FROM runs WHERE chat=q.chat AND status='running') ORDER BY q.id''')
        failed = False
        for item in pending:
            try:
                started[item['id']] = engine.start(store, item['chat'], item['prompt'], item['kind'], queued_id=item['id'])
            except (ValueError, OSError) as exc:
                if any(message in str(exc) for message in ('already has a running turn', 'already consumed',
                        'Wait for the active worker or reviewer', 'Wait for feature integration or publication')):
                    continue
                if not isinstance(exc, engine.QueuedLaunchError):
                    with store.db:
                        record_failure(store, item, exc)
                if submitting == item['id']:
                    submission_error = exc
                failed = True
        if not failed:
            break
    if submission_error:
        raise submission_error
    return started


def restore_submission(store, run_id, exc):
    """Restore a submission only while its prompt has not been handed to Codex."""
    row = store.db.execute('SELECT pending_submission FROM runs WHERE id=?', (run_id,)).fetchone()
    if not row[0]:
        return False
    item = json.loads(row[0])
    item.setdefault('question_id', None)
    item.setdefault('origin_chat', None)
    if item['question_id'] is not None:
        store.db.execute("UPDATE lead_questions SET status='awaiting_user',response_run=NULL WHERE id=? AND response_run=?",
                         (item['question_id'], run_id))
    store.db.execute("""INSERT INTO lead_queue(id,chat,prompt,kind,attachments,decision_id,decision_answer,question_id,origin_chat)
        VALUES(:id,:chat,:prompt,:kind,:attachments,:decision_id,:decision_answer,:question_id,:origin_chat)""", item)
    store.db.execute('UPDATE runs SET pending_submission=NULL WHERE id=?', (run_id,))
    record_failure(store, item, exc)
    return True


def record_failure(store, item, exc):
    """Mark the submission and issue its retry action in the caller's transaction."""
    if store.db.execute('UPDATE lead_queue SET failure=? WHERE id=? AND failure IS NULL',
                        (str(exc), item['id'])).rowcount:
        if item['decision_id'] is not None:
            store.db.execute('UPDATE inbox SET answer_queue=NULL WHERE id=? AND answer_queue=? AND closed IS NULL',
                             (item['decision_id'], item['id']))
        notice = f"Run failed: queued message could not start: {exc}\nMessage: {item['prompt']}\nRetry with /retry {item['id']}."
        store.db.execute('INSERT INTO inbox(chat,question,created,retry_queue) VALUES(?,?,?,?)',
                         (item['origin_chat'] or item['chat'],
                          notice, time.time(), item['id']))


def clear(store, chat_id, reset=False):
    if store.chat(chat_id)['role'] != 'lead':
        raise ValueError('Conversation controls are available for the Lead only')
    store.db.execute('BEGIN IMMEDIATE')
    with store.db:
        if reset and (store.db.execute("SELECT 1 FROM runs WHERE chat=? AND status='running'", (chat_id,)).fetchone()
                      or store.db.execute('SELECT 1 FROM lead_queue WHERE chat=? AND failure IS NULL', (chat_id,)).fetchone()):
            raise ValueError('Wait for the Lead and its queued messages before resetting. /clear only clears the view.')
        cutoff = store.db.execute('SELECT COALESCE(MAX(id),0) FROM messages WHERE chat=?', (chat_id,)).fetchone()[0]
        store.db.execute('UPDATE chats SET display_after=?,updated=? WHERE id=?',
                         (cutoff, time.time(), chat_id))
        if reset:
            store.db.execute('UPDATE chats SET thread=NULL,context_after=? WHERE id=?', (cutoff, chat_id))
    return ('Lead conversation reset; the next message starts a new Codex thread. ' if reset else 'Conversation view cleared. ') + 'History, tasks, and decisions are preserved.'
