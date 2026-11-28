"""Durable human messages and non-destructive conversation controls."""

import time

from . import engine


def submit(store, chat_id, prompt, kind='autoplan', retry_item=None):
    if not prompt.strip():
        raise ValueError('A message is required')
    chat = store.chat(chat_id)
    if chat['role'] != 'lead':
        kind = engine.agent_turn_kind(store, chat)
    name = chat['name']
    with store.db:
        if retry_item is not None:
            closed = store.db.execute("UPDATE inbox SET closed=? WHERE id=? AND chat=? AND category='delivery' AND closed IS NULL",
                                      (time.time(), retry_item, chat_id)).rowcount
            if not closed:
                raise ValueError('This delivery was already handled')
        queued = store.db.execute('INSERT INTO lead_queue(chat,prompt,kind) VALUES(?,?,?)', (chat_id, prompt, kind)).lastrowid
    store.message(chat_id, 'desk', f'Message queued for {name}:\n' + prompt)
    started = pump(store)
    if queued in started:
        return 'Started ' + started[queued]
    if store.rows('SELECT id FROM lead_queue WHERE id=?', (queued,)):
        return f'Message saved. {name} will read it on the next eligible turn.'
    return 'Message recorded. See Activity or Inbox for its status.'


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
            except engine.BusyTurn:
                continue
            except (ValueError, OSError) as exc:
                if 'already consumed' in str(exc):
                    continue
                with store.db:
                    removed = store.db.execute('DELETE FROM lead_queue WHERE id=?', (item['id'],)).rowcount
                    if removed:
                        delivery_failure(store, item['chat'], item['prompt'], exc)
                failed = True
        if not failed:
            break
    return started


def delivery_failure(store, chat, prompt, error):
    store.question(chat, f'Run failed: queued message could not start: {error}\nMessage: {prompt}',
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
