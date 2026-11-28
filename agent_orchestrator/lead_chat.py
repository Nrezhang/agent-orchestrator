"""Durable human messages and non-destructive conversation controls."""

import time

from . import engine


def submit(store, chat_id, prompt, kind='autoplan', *, decision=None):
    if not prompt.strip():
        raise ValueError('A message is required')
    if store.chat(chat_id)['role'] != 'lead':
        return 'Started ' + engine.start(store, chat_id, prompt, kind)
    with store.db:
        if decision is not None:
            number, answer = decision
            claimed = store.db.execute('UPDATE inbox SET answer=?,closed=? WHERE id=? AND chat=? AND closed IS NULL',
                                       (answer, time.time(), number, chat_id)).rowcount
            if not claimed:
                raise ValueError('This decision has already been answered or closed')
        queued = store.db.execute('INSERT INTO lead_queue(chat,prompt,kind) VALUES(?,?,?)',
                                  (chat_id, prompt, kind)).lastrowid
    store.message(chat_id, 'desk', 'Message queued for Lead:\n' + prompt)
    started = pump(store)
    if queued in started:
        return 'Started ' + started[queued]
    if store.rows('SELECT id FROM lead_queue WHERE id=?', (queued,)):
        return 'Message saved. Lead will read it after the current turn.'
    return 'Message recorded. See Lead updates or the inbox for its status.'


def pump(store):
    started = {}
    while True:
        pending = store.rows('''SELECT q.* FROM lead_queue q
            WHERE q.id=(SELECT MIN(id) FROM lead_queue WHERE chat=q.chat)
            AND NOT EXISTS(SELECT 1 FROM runs WHERE chat=q.chat AND status='running') ORDER BY q.id''')
        failed = False
        for item in pending:
            try:
                started[item['id']] = engine.start(store, item['chat'], item['prompt'], item['kind'], queued_id=item['id'])
            except (ValueError, OSError) as exc:
                if 'already has a running turn' in str(exc) or 'already consumed' in str(exc):
                    continue
                # The original prompt stays in history for deliberate retry.
                store.write('DELETE FROM lead_queue WHERE id=?', (item['id'],))
                store.question(item['chat'], 'Run failed: queued message could not start: ' + str(exc) + '\nMessage: ' + item['prompt'])
                failed = True
        if not failed:
            break
    return started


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
