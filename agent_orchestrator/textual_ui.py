"""Widget-based terminal workspace. Provider work and ledger reads stay off the UI loop."""
from __future__ import annotations

from contextlib import closing

import asyncio
import sqlite3
import sys
from pathlib import Path

from rich.text import Text
from rich.panel import Panel
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import OptionList
from textual.strip import Strip
from textual.css.query import NoMatches
from textual.widgets import Button, Footer, Label, RichLog, Select, Static, TabbedContent, TabPane, TextArea

from .graph import agent_tree
from .inbox import PENDING_INBOX, activity_actions, present, question_preview, route_project_reply
from .engine import account_limits
from .tui import agent_text, background, brief, clean, desk_text, display_status, lead_for, readable_status, task_for


def usage_text(usage: dict) -> str:
    cost = usage.get('estimated_cost')
    priced, runs = usage.get('priced_runs', 0), usage.get('runs', 0)
    estimate = 'Est. cost unavailable' if cost is None else f'Est. ${cost:.4f}'
    if cost is not None and priced < runs:
        estimate += f' ({priced}/{runs} runs priced)'
    limits = usage.get('account_limits', {})
    windows = limits.get('windows', [])
    quota = 'Account limits ' + ('loading…' if limits.get('status') == 'loading' else 'unavailable')
    if windows:
        labels = []
        for window in windows:
            minutes = window.get('window_minutes')
            duration = (f'{minutes / 1440:g}d' if minutes % 1440 == 0 else f'{minutes / 60:g}h' if minutes % 60 == 0 else f'{minutes:g}m') if minutes else ''
            labels.append(f"{window['name']} {duration} {window['remaining_percent']:g}% left".replace('  ', ' '))
        quota = 'Limits: ' + ' · '.join(labels)
        if limits.get('status') == 'stale':
            quota += ' (stale)'
    return (f"All projects · In {usage.get('input_tokens', 0):,} · Cached {usage.get('cached_tokens', 0):,} · "
            f"Out {usage.get('output_tokens', 0):,} · {estimate} · {quota}")


class ReplyDestination(ModalScreen):
    """Keep the original draft in place until the user picks its destination."""

    BINDINGS = [('escape', 'cancel', 'Keep editing')]
    DEFAULT_CSS = """
    ReplyDestination { align: center middle; }
    ReplyDestination > Vertical { width: 80%; height: auto; max-height: 80%; background: $surface; border: round $accent; }
    ReplyDestination OptionList { height: auto; max-height: 15; }
    """

    def __init__(self, questions):
        super().__init__()
        self.questions = questions

    def compose(self):
        with Vertical():
            yield Label('Where should this reply go?')
            yield OptionList(*(Text(f"#{q['id']} {question_preview(q)}") for q in self.questions),
                             'New message to Lead')

    def on_option_list_option_selected(self, event):
        self.dismiss(self.questions[event.option_index]['id'] if event.option_index < len(self.questions) else 0)

    def action_cancel(self):
        self.dismiss(None)


class ConversationLog(RichLog):
    """Rich messages with Textual's mouse-selection and clipboard protocol."""

    def get_selection(self, selection):
        return selection.extract('\n'.join(line.text for line in self.lines)), '\n'

    def selection_updated(self, selection):
        self.refresh()

    def render_line(self, y):
        x, scroll_y = self.scroll_offset
        row = scroll_y + y
        selection = self.text_selection
        if selection is not None and row < len(self.lines):
            text = Text.assemble(*[(seg.text, seg.style) for seg in self.lines[row].apply_style(self.rich_style)])
            span = selection.get_span(row)
            if span is not None:
                start, end = span
                text.stylize('bright_white on #245a81', start, len(text) if end == -1 else end)
            strip = Strip(text.render(self.app.console)).crop_extend(x, x + self.scrollable_content_region.width, self.rich_style)
        else:
            strip = super().render_line(y)
        return strip.apply_offsets(x, row)


def open_reader(root):
    db = sqlite3.connect((root / 'orchestrator.sqlite3').as_uri() + '?mode=ro', uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    return db


def read_reply_route(root, project, text):
    with closing(open_reader(root)) as db:
        return route_project_reply(db, project, text)


def read_state(root: Path, selected: str, revisions: dict) -> dict:
    """Read a consistent snapshot on a worker thread, without migrations or verification."""
    db = open_reader(root)
    try:
        db.execute('BEGIN')
        rows = lambda sql, args=(): [dict(row) for row in db.execute(sql, args)]
        chats = agent_tree(rows('SELECT c.*, p.name project_name FROM chats c JOIN projects p ON p.id=c.project ORDER BY p.name,c.created'))
        if not chats:
            return {'chats': []}
        chat = next((c for c in chats if c['id'] == selected), chats[0])
        lead = lead_for(chats, chat)
        messages = {}
        for id_ in {lead['id'], chat['id']}:
            cutoff = next(c for c in chats if c['id'] == id_).get('display_after', 0)
            revision = (db.execute('SELECT MAX(id) FROM messages WHERE chat=?', (id_,)).fetchone()[0], cutoff)
            if id_ not in revisions or revisions[id_] != revision:
                messages[id_] = (revision, list(reversed(rows('SELECT * FROM messages WHERE chat=? AND id>? ORDER BY id DESC LIMIT 150', (id_, cutoff)))))
        activity = rows("SELECT chat,text FROM messages WHERE id IN (SELECT MAX(id) FROM messages WHERE role='agent' GROUP BY chat)")
        usage = rows('''SELECT COALESCE(SUM(input_tokens),0) input_tokens,
            COALESCE(SUM(cached_tokens),0) cached_tokens, COALESCE(SUM(output_tokens),0) output_tokens,
            SUM(cost) estimated_cost, COUNT(*) runs, COUNT(cost) priced_runs FROM runs''')[0]
        tasks = rows('SELECT * FROM tasks ORDER BY created')
        return {'chats': chats, 'selected': chat['id'], 'lead': lead, 'messages': messages,
                'usage': usage,
                'queued': rows('SELECT chat,COUNT(*) count FROM lead_queue GROUP BY chat'),
                'delivery': rows("""SELECT
                    EXISTS(SELECT 1 FROM lead_queue q WHERE q.id=m.delivery_queue) queued,
                    EXISTS(SELECT 1 FROM messages r WHERE r.chat=m.chat AND r.role='you'
                           AND r.delivery_queue=m.delivery_queue) delivered
                    FROM messages m WHERE m.chat=? AND m.role='desk' AND m.delivery_queue IS NOT NULL
                    ORDER BY m.id DESC LIMIT 1""", (chat['id'],)),
                'tasks': tasks,
                'activity': {m['chat']: m['text'] for m in activity},
                'questions': present(rows(PENDING_INBOX + ' ORDER BY i.created'),
                                     chats, tasks, rows('SELECT * FROM lead_questions'))}
    finally:
        db.close()


def branch_paths(chats):
    """Continuation rails follow the normalized parent tree, including review branches."""
    children = {}
    by_id = {c['id']: c for c in chats}
    for chat in chats:
        children.setdefault(chat['graph_parent'], []).append(chat['id'])
    paths = {}
    for chat in chats:
        path, node = [], chat
        while node['graph_parent'] is not None:
            siblings = children[node['graph_parent']]
            path.append(siblings[-1] != node['id'])
            node = by_id[node['graph_parent']]
        paths[chat['id']] = tuple(reversed(path))[-4:]
    return paths


class BranchLines(Static):
    def __init__(self, path):
        super().__init__(classes='branch-lines')
        self.path = path
        self.styles.width = len(path) * 3

    def on_resize(self):
        self.refresh()

    def render(self):
        if not self.path:
            return Text('')
        rails = ''.join('│  ' if continued else '   ' for continued in self.path[:-1])
        lines = []
        for y in range(self.size.height):
            joint = ('├──' if self.path[-1] else '└──') if y == 2 else '│  ' if y < 2 or self.path[-1] else '   '
            lines.append(rails + joint)
        return Text('\n'.join(lines), style='cyan', no_wrap=True)


class Composer(TextArea):
    BINDINGS = [Binding('enter', 'send', 'Send', show=False),
                Binding('ctrl+enter', 'send', 'Send', show=False),
                Binding('shift+enter', 'new_line', 'New line', show=False)]

    class Send(Message):
        pass

    async def _on_key(self, event):
        if event.key in ('enter', 'ctrl+enter'):
            event.stop()
            event.prevent_default()
            self.action_send()
        elif event.key == 'shift+enter':
            event.stop()
            event.prevent_default()
            self.action_new_line()
        else:
            await super()._on_key(event)

    def action_send(self):
        if self.id == 'agent-composer':
            self.app.send_activity()
        else:
            self.post_message(self.Send())

    def action_new_line(self):
        self.insert('\n')


class AgentCard(Static, can_focus=True):
    BINDINGS = [Binding('enter', 'open', 'Open agent', show=False)]

    class Open(Message):
        def __init__(self, chat_id):
            super().__init__()
            self.chat_id = chat_id

    def __init__(self, chat_id):
        super().__init__(classes='agent-card', markup=False)
        self.chat_id = chat_id
        self.last_content = None

    def on_resize(self):
        # Match the card plus its bottom gap without making auto-height rows expand.
        if self.parent:
            for branch in self.parent.query(BranchLines):
                branch.styles.height = self.outer_size.height + self.styles.margin.bottom

    def action_open(self):
        self.post_message(self.Open(self.chat_id))

    def on_click(self):
        self.focus()
        self.action_open()


class OverseerApp(App):
    TITLE = 'Overseer'
    CSS = """
    Screen { background: $background; }
    #heading { height: 3; padding: 1 2; text-style: bold; color: $text; }
    #workspace { height: 1fr; }
    #main, #team { width: 1fr; padding: 0 1; }
    #main { border-right: solid $panel; }
    .section-title { height: 2; text-style: bold; }
    RichLog { height: 1fr; background: $surface; padding: 1 2; }
    #composer { height: 6; border: round $primary; margin-top: 1; }
    #decision-select, #decision-option { height: 3; }
    #decision-question { height: auto; max-height: 4; color: $warning; }
    #composer:focus { border: heavy $accent; }
    #compose-actions { height: 3; align-vertical: middle; }
    #compose-help { width: 1fr; color: $text-muted; padding: 1 0; }
    #send { min-width: 8; }
    #notice { height: auto; max-height: 3; color: $warning; }
    #team-tabs { height: 1fr; }
    TabPane { padding: 0; }
    #cards { height: 1fr; padding: 0 1; }
    .agent-row { height: auto; }
    .branch-lines { height: 1; }
    .agent-card { width: 1fr; height: auto; min-height: 6; border: round $panel; padding: 0 1; margin-bottom: 1; }
    .agent-card:hover { border: round $primary; }
    .agent-card:focus, .agent-card.selected { border: heavy $accent; background: $boost; }
    .agent-card.attention { border: round $warning; }
    .agent-card.attention:focus { border: heavy $accent; }
    #agent-name { height: auto; padding: 1; text-style: bold; }
    #activity-body { height: 1fr; }
    #agent-log { min-height: 5; }
    #agent-composer { height: 3; }
    #agent-detail { height: auto; }
    #agent-controls { height: auto; }
    #back { width: 100%; }
    #questions { height: 1fr; }
    #usage { height: auto; max-height: 3; padding: 0 1; color: $text-muted; background: $panel; }
    .narrow #workspace { layout: vertical; }
    .narrow #main, .narrow #team { width: 100%; height: 1fr; }
    .narrow #main { border-right: none; }
    .narrow #composer { height: 3; margin-top: 0; }
    .narrow #heading { height: 1; padding: 0 1; }
    """
    BINDINGS = [Binding('ctrl+q', 'quit', 'Close'), Binding('ctrl+r', 'toggle_output', 'Full output'),
                Binding('escape', 'all_agents', 'All agents'), Binding('ctrl+l', 'compose', 'Message Lead'), Binding('ctrl+c', 'screen.copy_text', 'Copy selection')]

    def __init__(self, store, selected, demo=False):
        super().__init__()
        self.root, self.selected, self.demo = store.root, selected, demo
        self.state = {}
        self.revisions, self.messages, self.rendered = {}, {}, {}
        self.cards, self.drafts = {}, {}
        self.tree_signature = None
        self.lead_id = None
        self.raw_output = False
        self.refreshing = False
        self.sending = False
        self.question_content = None
        self.layout_size = None
        self.decision_id = 0
        self.decision_signature = None
        self.activity_key = None
        self.activity_signature = None
        self.activity_status = {}
        self.activity_sending = set()

    def compose(self) -> ComposeResult:
        yield Static('Overseer', id='heading', markup=False)
        with Horizontal(id='workspace'):
            with Vertical(id='main'):
                yield Label('Chat with Lead', classes='section-title')
                yield ConversationLog(id='chat', wrap=True, min_width=1, markup=False, highlight=False, max_lines=5000)
                yield Select([('Message Lead or answer a question', 0)], allow_blank=False, id='decision-select')
                yield Static('', id='decision-question', markup=False)
                yield Select([], prompt='Choose a suggested answer, or type your own', id='decision-option')
                yield Composer(id='composer', soft_wrap=True, tab_behavior='focus')
                with Horizontal(id='compose-actions'):
                    yield Static('Enter sends · Shift-Enter new line', id='compose-help')
                    yield Button('Send', id='send', variant='primary')
                yield Static('', id='notice', markup=False)
            with Vertical(id='team'):
                yield Label('Your team', classes='section-title')
                with TabbedContent(id='team-tabs'):
                    with TabPane('Agents', id='agents'):
                        yield VerticalScroll(id='cards')
                    with TabPane('Activity', id='activity'):
                        with VerticalScroll(id='activity-body'):
                            yield Button('← All agents', id='back')
                            yield Static('Select an agent', id='agent-name', markup=False)
                            yield ConversationLog(id='agent-log', wrap=True, min_width=1, markup=False, highlight=False, max_lines=5000)
                            with Vertical(id='agent-controls'):
                                yield Select([('New direction', ('direction', None))], allow_blank=False, id='agent-action')
                                yield Static('', id='agent-detail', markup=False)
                                yield Select([], prompt='Choose an answer or type your own', id='agent-option')
                                yield Composer(id='agent-composer', soft_wrap=True, tab_behavior='focus')
                                yield Button('Send direction', id='agent-send')
                                yield Static('', id='agent-status', markup=False)
                    with TabPane('Inbox', id='questions-pane'):
                        yield ConversationLog(id='questions', wrap=True, min_width=1, markup=False, highlight=False)
        yield Static('Loading usage…', id='usage', markup=False)
        yield Footer()

    async def on_mount(self):
        self.query_one('#decision-select').display = False
        self.query_one('#decision-option').display = False
        self.query_one('#decision-question').display = False
        self.query_one('#composer').border_title = 'Message Lead'
        self.query_one('#composer').focus()
        self.layout_size = self.size
        self.set_class(self.size.width < 100, 'narrow')
        await self.refresh_state()
        self.set_interval(.5, self.refresh_state)

    def on_resize(self):
        if self.size == self.layout_size:
            return
        self.layout_size = self.size
        self.rendered.clear()
        self.set_class(self.size.width < 100, 'narrow')

    async def refresh_state(self):
        if self.refreshing or not self.screen_stack or isinstance(self.screen, ReplyDestination):
            return
        self.refreshing = True
        requested = self.selected
        try:
            state = await asyncio.to_thread(read_state, self.root, requested, dict(self.revisions))
            if requested != self.selected or not state['chats']:
                return
            self.state, self.selected = state, state['selected']
            if not self.demo:
                state['usage']['account_limits'] = account_limits()
            for id_, (revision, messages) in state['messages'].items():
                self.revisions[id_], self.messages[id_] = revision, messages
            lead = state['lead']
            if self.lead_id != lead['id']:
                composer = self.query_one('#composer', Composer)
                if self.lead_id:
                    self.drafts[self.draft_key()] = composer.text
                self.lead_id = lead['id']
                self.decision_id = 0
                composer.load_text(self.drafts.get(self.lead_id, ''))
            self.update_decisions()
            self.update_activity()
            queued = next((q['count'] for q in state['queued'] if q['chat'] == self.lead_id), 0)
            self.query_one('#compose-help', Static).update(f'{queued} messages queued · Enter sends' if queued else 'Enter sends · Shift-Enter new line')
            heading = f"Overseer  /  {lead['project_name']}    {sum(c['status'] == 'running' for c in state['chats'])} working"
            self.query_one('#heading', Static).update(heading)
            self.query_one('#usage', Static).update(usage_text(state['usage']))
            await self.update_cards()
            self.render_conversations()
        except NoMatches:
            # The screen may unmount while a background read finishes.
            return
        except (sqlite3.Error, OSError) as exc:
            self.query_one('#notice', Static).update('Unable to refresh. Retrying automatically. ' + str(exc))
        finally:
            self.refreshing = False

    @on(TabbedContent.TabActivated)
    def tab_opened(self):
        # Hidden panes have zero width. Wait for layout before wrapping their text.
        self.call_after_refresh(self.render_conversations)

    def draft_key(self):
        return f'{self.lead_id}:decision:{self.decision_id}' if self.decision_id else self.lead_id

    def pending_decisions(self):
        return [q for q in self.state.get('questions', []) if q['kind'] == 'decision'
                and q['project'] == self.state.get('lead', {}).get('project')]

    def update_decisions(self):
        decisions = self.pending_decisions()
        signature = (self.lead_id, decisions)
        if signature == self.decision_signature:
            return
        self.decision_signature = signature
        if self.decision_id and not any(q['id'] == self.decision_id for q in decisions):
            self.select_decision(0)
        selector = self.query_one('#decision-select', Select)
        selector.set_options([('Message Lead or answer a question', 0)] + [(f"Reply to #{q['id']}: {clean(q['summary'])[:90]}", q['id']) for q in decisions])
        selector.value = self.decision_id
        selector.display = bool(decisions)
        self.render_decision()

    def select_decision(self, number):
        if number == self.decision_id:
            return
        composer = self.query_one('#composer', Composer)
        self.drafts[self.draft_key()] = composer.text
        self.decision_id = number
        composer.load_text(self.drafts.get(self.draft_key(), ''))
        self.render_decision()

    def render_decision(self):
        decision = next((q for q in self.pending_decisions() if q['id'] == self.decision_id), None)
        self.query_one('#composer').border_title = f'Reply to decision #{self.decision_id}' if decision else 'Message Lead'
        question = self.query_one('#decision-question', Static)
        question.display = bool(decision)
        question.update(clean(decision['detail']) if decision else '')
        options = self.query_one('#decision-option', Select)
        options.set_options([(f"{index}. {clean(option['label'])}", str(index))
                             for index, option in enumerate(decision['options'], 1)] if decision else [])
        options.display = bool(decision and decision['options'])

    @on(Select.Changed, '#decision-select')
    def decision_selected(self, event):
        if event.value == self.query_one('#decision-select', Select).value and isinstance(event.value, int):
            self.select_decision(event.value)

    @on(Select.Changed, '#decision-option')
    def decision_option_selected(self, event):
        if isinstance(event.value, str) and self.decision_id:
            self.query_one('#composer', Composer).load_text(event.value)
            self.query_one('#composer').focus()

    def update_activity(self):
        chat = next(c for c in self.state['chats'] if c['id'] == self.selected)
        controls = self.query_one('#agent-controls')
        controls.display = chat['role'] in ('worker', 'reviewer')
        if not controls.display:
            return
        items = [q for q in self.state['questions'] if q['recipient'] == chat['id'] and q['project'] == chat['project']]
        signature = (chat['id'], items)
        if signature != self.activity_signature:
            self.activity_signature = signature
            options = [('New direction', ('direction', None))]
            for item in items:
                options.extend((f"{action.capitalize()} #{item['id']} · {clean(item['summary'])[:64]}", (action, item['id']))
                               for action in activity_actions(item))
            selector = self.query_one('#agent-action', Select)
            choice = self.activity_key[2:] if self.activity_key and self.activity_key[:2] == (chat['project'], chat['id']) else options[0][1]
            if choice not in [value for _, value in options]:
                if self.query_one('#agent-composer', Composer).text:
                    options.append((f"Resolved item #{choice[1]}", choice))
                else:
                    choice = options[0][1]
            selector.set_options(options)
            selector.value = choice
            self.select_activity(choice)
        key = self.activity_key
        if key and key[2] == 'answer' and key not in self.activity_sending:
            reopened = next((q for q in items if q['id'] == key[3] and q.get('answer')), None)
            if reopened:
                editor = self.query_one('#agent-composer', Composer)
                saved = reopened['answer']
                if self.activity_initial_text != saved and editor.text == self.activity_initial_text:
                    editor.load_text(saved)
                self.activity_initial_text = saved
                self.activity_status[key] = 'Answer delivery failed. Edit or retry your saved answer.'
        self.render_activity_status()

    def select_activity(self, choice):
        action, number = choice
        key = (self.state['lead']['project'], self.state['selected'], action, number)
        editor = self.query_one('#agent-composer', Composer)
        item = next((q for q in self.activity_signature[1] if q['id'] == number), None)
        if self.activity_key != key:
            if self.activity_key:
                if editor.text == self.activity_initial_text:
                    self.drafts.pop(self.activity_key, None)
                else:
                    self.drafts[self.activity_key] = editor.text
            self.activity_key = key
            original = (item.get('answer') or '') if item and action == 'answer' else ''
            if action == 'retry' and item and item['options']:
                original = item['options'][0]['value']
            self.activity_initial_text = original
            editor.load_text(self.drafts.get(key, original))
        detail = self.query_one('#agent-detail', Static)
        detail.update(clean(item['detail']) if item else 'This item has been resolved.' if number else '')
        options = self.query_one('#agent-option', Select)
        options.set_options([(clean(o['label']), o['value']) for o in item['options']] if item and action == 'answer' else [])
        options.display = bool(item and action == 'answer' and item['options'])
        editor.display = action in ('direction', 'answer', 'repair', 'retry')
        editor.border_title = {'direction': 'New direction', 'answer': 'Your answer', 'repair': 'Repair instructions', 'retry': 'Retry message'}.get(action, '')
        self.query_one('#agent-send', Button).label = {'direction': 'Send direction', 'answer': 'Send answer'}.get(action, action.capitalize())
        self.render_activity_status()

    def render_activity_status(self):
        key = self.activity_key
        if key is None:
            return
        queued = next((q['count'] for q in self.state['queued'] if q['chat'] == key[1]), 0)
        unavailable = key[3] is not None and not any(
            q['id'] == key[3] and key[2] in activity_actions(q) for q in self.activity_signature[1])
        status = 'This action is no longer available. Choose how to use your draft.' if unavailable else self.activity_status.get(key, '')
        delivery = self.state.get('delivery', [])
        if delivery and not any(k[1] == key[1] for k in self.activity_sending):
            if status.startswith(('Message saved.', 'Started ', 'Answer submitted.', 'Message recorded.')):
                status = ''
            receipt = delivery[0]
            feedback = ('Last message: delivered.' if receipt['delivered'] else
                        'Last message: queued for the agent’s next turn.' if receipt['queued'] else
                        'Last message: delivery not confirmed. Check Activity or Inbox.')
            status = feedback + ('\n' + status if status else '')
        self.query_one('#agent-status', Static).update(status + (f' · {queued} queued' if queued else ''))
        self.query_one('#agent-send', Button).disabled = key in self.activity_sending or unavailable

    @on(Select.Changed, '#agent-action')
    def activity_selected(self, event):
        if isinstance(event.value, tuple) and event.value == event.select.value and self.activity_signature:
            self.select_activity(event.value)

    @on(Select.Changed, '#agent-option')
    def activity_option_selected(self, event):
        if isinstance(event.value, str) and event.value == event.select.value and event.select.display:
            editor = self.query_one('#agent-composer', Composer)
            editor.load_text(event.value)
            editor.focus()

    @on(Button.Pressed, '#agent-send')
    def send_activity(self):
        key = self.activity_key
        if not key or key[1] != self.selected or self.query_one('#agent-send', Button).disabled:
            return
        editor = self.query_one('#agent-composer', Composer)
        if self.demo:
            self.activity_status[key] = 'Preview only. Open a project to send messages.'
            self.render_activity_status()
            return
        if key[2] in ('answer', 'direction', 'retry') and not editor.text.strip():
            editor.focus()
            return
        self.activity_sending.add(key)
        self.activity_status[key] = 'Sending…'
        self.render_activity_status()
        self.run_worker(self.deliver_activity(key, editor.text), exit_on_error=False)

    async def deliver_activity(self, key, original):
        project, chat, action, number = key
        editor = self.query_one('#agent-composer', Composer)
        try:
            result = await asyncio.to_thread(background, self.root, chat, original, (project, number, action))
            self.activity_status[key] = 'Message saved.' if result.startswith('Message saved.') else result
            if key == self.activity_key and editor.text == original:
                self.activity_initial_text = ''
                editor.load_text('')
            elif key == self.activity_key and action == 'answer':
                self.activity_initial_text = original
            if self.drafts.get(key) == original:
                self.drafts.pop(key)
        except Exception as exc:
            self.activity_status[key] = 'Could not send: ' + str(exc)
        finally:
            self.activity_sending.discard(key)
            self.render_activity_status()
            await self.refresh_state()

    def render_conversations(self):
        if not self.state or not self.query('#chat'):
            return
        self.update_log('chat', self.lead_id, 'Lead')
        selected = next((c for c in self.state['chats'] if c['id'] == self.selected), None)
        if selected:
            self.query_one('#agent-name', Static).update(selected['name'])
            self.update_log('agent-log', self.selected, selected['name'])
        log = self.query_one('#questions', RichLog)
        width = log.scrollable_content_region.width
        if self.query_one('#team-tabs', TabbedContent).active != 'questions-pane' or width < 2:
            return
        project = self.state['lead']['project']
        questions = [q for q in self.state['questions'] if any(c['id'] == q['chat'] and c['project'] == project for c in self.state['chats'])]
        key = (questions, width)
        if key != self.question_content:
            self.question_content = key
            log.clear()
            decisions = sum(q['kind'] == 'decision' for q in questions)
            log.write(Text(f'{decisions} decisions · {len(questions) - decisions} notices for your project.\n'), width=width)
            for q in questions:
                log.write(Text(clean(f"{q['title']} · #{q['id']}\n{q['context']}\n{q['summary']}\n\n{q['action']}\n{q['command']}\n")), width=width)
                if q['detail'] != q['summary']:
                    log.write(Text('Full original message: /inbox\n'), width=width)
            if not questions:
                log.write(Text('No decisions or notices waiting.'), width=width)

    async def update_cards(self):
        chats = self.state['chats']
        ids = [c['id'] for c in chats]
        paths = branch_paths(chats)
        signature = [(id_, paths[id_]) for id_ in ids]
        if self.tree_signature != signature:
            self.tree_signature = signature
            container = self.query_one('#cards', VerticalScroll)
            await container.remove_children()
            self.cards = {id_: AgentCard(id_) for id_ in ids}
            await container.mount(*(Horizontal(BranchLines(paths[id_]), self.cards[id_], classes='agent-row') for id_ in ids))
        for chat in chats:
            card = self.cards[chat['id']]
            status = display_status(chat, task_for(self.state['tasks'], chat))
            activity = self.state['activity'].get(chat['id'], '')
            failed_review = chat['role'] == 'reviewer' and agent_text(activity).startswith('Changes needed')
            if failed_review and status not in ('running', 'failed', 'interrupted'):
                status = 'changes_needed'
            parent = next((c for c in chats if c['id'] == chat.get('graph_parent')), None)
            relation = ('Reviewing: ' if chat['role'] == 'reviewer' else 'Assigned by: ') + parent['name'] if parent else 'Plans work and handles your questions' if chat['role'] == 'lead' else 'Working independently'
            summary = brief(activity, 65, 2)[0] if activity else 'Updates will appear here'
            content = (chat['name'], readable_status(status), relation, summary)
            if card.last_content != content:
                body = Text()
                body.append(content[0] + '\n', style='bold')
                body.append(content[1] + '\n', style='yellow' if status in ('failed', 'blocked', 'changes_needed', 'interrupted') else 'cyan')
                body.append(content[2] + '\n', style='dim')
                body.append(content[3])
                card.update(body)
                card.last_content = content
            card.set_class(chat['id'] == self.selected, 'selected')
            card.set_class(status in ('failed', 'blocked', 'changes_needed', 'interrupted'), 'attention')
            card.border_title = 'Selected · Enter to open' if chat['id'] == self.selected else ''

    def update_log(self, widget_id, chat_id, name):
        if widget_id == 'agent-log' and self.query_one('#team-tabs', TabbedContent).active != 'activity':
            return
        log = self.query_one('#' + widget_id, RichLog)
        if log.text_selection is not None:
            if self.rendered.get(widget_id, (None,))[0] == chat_id:
                return  # Keep the selected text stationary while new output arrives.
            self.screen.clear_selection()
        width = log.scrollable_content_region.width
        if width < 2:
            return
        key = (chat_id, self.revisions.get(chat_id), self.raw_output, width)
        if self.rendered.get(widget_id) == key:
            return
        self.rendered[widget_id] = key
        log = self.query_one('#' + widget_id, RichLog)
        following = log.is_vertical_scroll_end
        position = log.scroll_y
        log.clear()
        log.write(Text('Recent conversation · up to 150 messages\n', style='dim'))
        hidden = False
        for msg in self.messages.get(chat_id, []):
            role = msg['role']
            if role == 'tool' and not self.raw_output:
                if not hidden:
                    log.write(Text('Activity details hidden · Ctrl-R to show\n', style='dim'))
                hidden = True
                continue
            hidden = False
            body = msg['text'] if self.raw_output else desk_text(msg['text']) if role == 'desk' else agent_text(msg['text'])
            if not body:
                continue
            outgoing = role == 'you'
            label = {'you': 'You → Lead' if chat_id == self.lead_id else 'Instructions → ' + name,
                     'agent': name + ' replies', 'desk': 'Update', 'tool': 'Activity',
                     'error': 'Needs attention', 'check': 'Checks'}.get(role, 'Update')
            content_width = max(1, min(78, width - (4 if outgoing else 0)))
            content = clean(body) if self.raw_output else '\n'.join(brief(body, content_width, 8))
            if outgoing:
                # A border and explicit sender remain distinct without color support.
                message = Panel(Text(content), title=Text(label, style='bold'),
                                title_align='left', padding=(0, 1),
                                style='bright_white on #17364a', border_style='bright_cyan')
            else:
                message = Text()
                message.append(label + '\n', style='bold green' if role == 'agent' else 'bold yellow' if role == 'error' else 'dim')
                message.append(content, style='default')
            log.write(message, width=width)
            log.write('', width=width)
        if not self.messages.get(chat_id):
            log.write(Text('Tell Lead what you would like to build.' if widget_id == 'chat' else 'Updates will appear here.'))
        if following:
            log.scroll_end(animate=False)
        else:
            log.scroll_to(y=position, animate=False)

    @on(AgentCard.Open)
    async def open_agent(self, event):
        self.selected = event.chat_id
        await self.refresh_state()
        self.query_one('#team-tabs', TabbedContent).active = 'activity'
        self.query_one('#agent-log').focus()
        self.call_after_refresh(self.render_conversations)

    @on(Button.Pressed, '#back')
    def action_all_agents(self):
        self.query_one('#team-tabs', TabbedContent).active = 'agents'
        if self.selected in self.cards:
            self.cards[self.selected].focus()

    def copy_to_clipboard(self, text):
        super().copy_to_clipboard(text)
        if sys.platform == 'darwin':
            # macOS Terminal does not support OSC 52; use its native clipboard too.
            self.run_worker(self.copy_on_macos(text), exit_on_error=False)

    async def copy_on_macos(self, text):
        try:
            process = await asyncio.create_subprocess_exec('/usr/bin/pbcopy', stdin=asyncio.subprocess.PIPE)
            await asyncio.wait_for(process.communicate(text.encode('utf-8')), timeout=3)
            if process.returncode:
                self.notify('Clipboard copy failed. Try your terminal’s Copy command.', severity='warning')
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            self.notify('Clipboard copy timed out.', severity='warning')
        except OSError:
            self.notify('Use your terminal’s Copy command.', severity='warning')

    def action_compose(self):
        self.query_one('#composer').focus()

    def action_toggle_output(self):
        self.raw_output = not self.raw_output
        self.query_one('#chat').border_title = 'Full output' if self.raw_output else 'Summary'
        self.query_one('#agent-log').border_title = 'Full output' if self.raw_output else 'Summary'
        if self.state:
            self.update_log('chat', self.lead_id, 'Lead')
            chat = next(c for c in self.state['chats'] if c['id'] == self.selected)
            self.update_log('agent-log', self.selected, chat['name'])

    @on(Composer.Send)
    @on(Button.Pressed, '#send')
    async def send_message(self):
        composer = self.query_one('#composer', Composer)
        text = composer.text.strip()
        if not text or not self.lead_id or self.sending or self.state.get('selected') != self.selected:
            return
        if text == '/quit':
            self.exit()
            return
        if self.demo and text.split()[0] not in ('/help', '/tasks', '/inbox', '/usage', '/skills'):
            self.query_one('#notice', Static).update('Preview only. Open a project to send messages.')
            return
        target = self.lead_id
        draft_key = self.draft_key()
        if self.decision_id or text.startswith('/'):
            self.send_to(target, draft_key, text, self.decision_id)
            return
        self.sending = True
        try:
            number, matches = await asyncio.to_thread(read_reply_route, self.root, self.state['lead']['project'], text)
        except sqlite3.Error as exc:
            self.query_one('#notice', Static).update('Could not route reply: ' + str(exc))
            return
        finally:
            self.sending = False
        if self.draft_key() != draft_key or composer.text.strip() != text:
            return
        if matches:
            def choose(number):
                if number is not None and self.lead_id == target and self.draft_key() == draft_key:
                    self.send_to(target, draft_key, text, number)
            self.push_screen(ReplyDestination(matches), choose)
            return
        self.send_to(target, draft_key, text, number)

    def send_to(self, target, draft_key, original, number):
        composer = self.query_one('#composer', Composer)
        if number:
            text = f'/answer {number} {original}'
        elif original.startswith('/'):
            text = original
        else:
            text = '/run ' + original
        self.sending = True
        composer.load_text('')
        self.drafts[draft_key] = ''
        self.query_one('#send', Button).disabled = True
        self.query_one('#notice', Static).update('Sending to Lead…')
        self.run_worker(self.deliver(target, text, original, draft_key), exit_on_error=False)

    async def deliver(self, target, text, original=None, draft_key=None):
        try:
            await asyncio.to_thread(background, self.root, target, text)
            if not self.query('#notice'):
                return
            self.query_one('#notice', Static).update('')
            await self.refresh_state()
        except Exception as exc:
            self.drafts[draft_key or target] = original or text
            if not self.query('#notice'):
                return
            if self.draft_key() == (draft_key or target) and not self.query_one('#composer', Composer).text:
                self.query_one('#composer', Composer).load_text(original or text)
            self.query_one('#notice', Static).update('Could not send: ' + str(exc))
        finally:
            self.sending = False
            for button in self.query('#send'):
                button.disabled = False


def launch(store, selected, demo=False):
    OverseerApp(store, selected, demo).run()
