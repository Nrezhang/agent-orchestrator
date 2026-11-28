"""Durable human messages and non-destructive conversation controls."""

import time

from . import engine


def submit(store, chat_id, prompt, kind='autoplan', retry_item=None, question=None, answer=None, *, decision=None):
    if not prompt.strip():
        raise ValueError('A message is required')
    chat = store.chat(chat_id)
    if chat['role'] != 'lead':
        kind = engine.agent_turn_kind(store, chat)
    name = chat['name']
    with store.db:
        if decision:
            number, selected = decision
            if not store.db.execute("UPDATE inbox SET answer=?,closed=? WHERE id=? AND chat=? AND closed IS NULL",
                                    (selected, time.time(), number, chat_id)).rowcount:
                raise ValueError("This decision has already been answered")
        if retry_item is not None:
            closed = store.db.execute("UPDATE inbox SET closed=? WHERE id=? AND chat=? AND category='delivery' AND closed IS NULL",
                                      (time.time(), retry_item, chat_id)).rowcount
            if not closed:
                raise ValueError('This delivery was already handled')
        if question:
            claimed = store.db.execute("""UPDATE lead_questions SET status='queued' WHERE id=? AND worker=?
                AND status='awaiting_user' AND response_run IS NULL AND inbox_id IN (SELECT id FROM inbox WHERE closed IS NULL)""",
                (question['id'], chat_id)).rowcount
            if not claimed:
                raise ValueError('Question reply is already being handled')
            store.db.execute("UPDATE inbox SET closed=?,answer=? WHERE id=?", (time.time(), answer, question['inbox_id']))
        queued = store.db.execute('INSERT INTO lead_queue(chat,prompt,kind,question_id) VALUES(?,?,?,?)',
                                  (chat_id, prompt, kind, question['id'] if question else None)).lastrowid
    if question:
        store.message(question['lead'], 'you', answer)
    store.message(chat_id, 'desk', f'Message queued for {name}:\n' + prompt, delivery_queue=queued)
    started = pump(store)
    if question and store.one('SELECT status FROM lead_questions WHERE id=?', (question['id'],))['status'] == 'awaiting_user':
        raise ValueError('Could not deliver the answer. Your response is saved for retry.')
    if queued in started:
        return 'Answer submitted.' if question else 'Started ' + started[queued]
    if store.rows('SELECT id FROM lead_queue WHERE id=?', (queued,)):
        return f'Message saved. {name} will read it on the next eligible turn.'
    return 'Message recorded. See Activity or Inbox for its status.'


def pump(store):
    started = {}
    while True:
        pending = store.rows('''SELECT q.* FROM lead_queue q
            WHERE q.reserved_run IS NULL AND q.id=(SELECT MIN(id) FROM lead_queue WHERE chat=q.chat)
            AND NOT EXISTS(SELECT 1 FROM runs WHERE chat=q.chat AND status='running') ORDER BY q.id''')
        failed = False
        for item in pending:
            try:
                started[item['id']] = engine.start(store, item['chat'], item['prompt'], item['kind'], queued_id=item['id'])
            except engine.BusyTurn:
                continue
            except (ValueError, OSError) as exc:
                if 'already consumed' in str(exc):
                    continue
                with store.db:
                    fail_queued(store, item, exc)
                failed = True
        if not failed:
            break
    return started


def fail_queued(store, item, error):
    removed = store.db.execute('DELETE FROM lead_queue WHERE id=? AND reserved_run IS ?', (item['id'], item['reserved_run'])).rowcount
    if not removed:
        return
    if item['question_id']:
        reopened = store.db.execute("""UPDATE lead_questions SET status='awaiting_user',response_run=NULL
            WHERE id=? AND worker=? AND status IN ('queued','answered') AND response_run IS ?""",
            (item['question_id'], item['chat'], item['reserved_run'])).rowcount
        if not reopened:
            return
        store.db.execute("UPDATE inbox SET closed=NULL WHERE id=(SELECT inbox_id FROM lead_questions WHERE id=?)", (item['question_id'],))
        store.message(item['chat'], 'error', f'Could not send the answer. Select Answer to retry: {error}')
    else:
        delivery_failure(store, item['chat'], item['prompt'], error)


def delivery_failure(store, chat, prompt, error):
    store.question(chat, f'Run failed: message delivery was not confirmed: {error}\nMessage: {prompt}',
                   category='delivery', options=[{'label': 'Original message', 'value': prompt}])


def clear(store, chat_id, reset=False):
    if store.chat(chat_id)['role'] != 'lead':
        raise ValueError('Conversation controls are available for the Lead only')
    store.db.execute('BEGIN IMMEDIATE')
    with store.db:
        if reset and (store.db.execute("SELECT 1 FROM runs WHERE chat=? AND status='running'", (chat_id,)).fetchone()
                      or store.db.execute('SELECT 1 FROM lead_queue WHERE chat=?', (chat_id,)).fetchone()):
            raise ValueError('Wait for the Lead and its queued messages before resetting. /clear only clears the view.')
        cutoff = store.db.execute('SELECT COALESCE(MAX(id),0) FROM messages WHERE chat=?', (chat_id,)).fetchone()[0]
        store.db.execute('UPDATE chats SET display_after=?,updated=? WHERE id=?',
                         (cutoff, time.time(), chat_id))
        if reset:
            store.db.execute('UPDATE chats SET thread=NULL,context_after=? WHERE id=?', (cutoff, chat_id))
    return ('Lead conversation reset; the next message starts a new Codex thread. ' if reset else 'Conversation view cleared. ') + 'History, tasks, and decisions are preserved.'
