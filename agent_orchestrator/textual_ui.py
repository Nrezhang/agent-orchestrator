"""Widget-based terminal workspace. Provider work and ledger reads stay off the UI loop."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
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
from textual.widgets.option_list import Option
from textual.strip import Strip
from textual.css.query import NoMatches
from textual.widgets import Button, Footer, Input, Label, OptionList, RichLog, Select, Static, TabbedContent, TabPane, TextArea

from .graph import agent_tree
from .features import CheckSettingsFileError, ProjectCheckConfigurationError, read_project_check
from .inbox import present, task_revision, terminal_items
from .engine import account_limits, parse_json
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


def read_state(root: Path, selected: str, revisions: dict, detail_id=None) -> dict:
    """Read a consistent snapshot on a worker thread, without migrations or verification."""
    db = sqlite3.connect((root / 'orchestrator.sqlite3').as_uri() + '?mode=ro', uri=True, timeout=1)
    db.row_factory = sqlite3.Row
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
        questions = present(rows('SELECT * FROM inbox WHERE closed IS NULL ORDER BY created,id'),
                            chats, tasks, rows('SELECT * FROM lead_questions'))
        for q in questions:
            if q['id'] == detail_id and q['project'] == lead['project'] and q['kind'] == 'review' and q.get('findings') is None:
                latest = rows("SELECT text FROM messages WHERE chat=? AND role='agent' AND ts<=? ORDER BY id DESC LIMIT 1",
                              (q['chat'], q['created']))
                if latest:
                    try:
                        findings = parse_json(latest[0]['text']).get('findings')
                    except ValueError:
                        continue
                    if isinstance(findings, list) and q['detail'].startswith('QA found issues: ' + '; '.join(map(str, findings)) + '.'):
                        q['findings'] = json.dumps(findings)
        settings_error = None
        try:
            configured = bool(read_project_check(root, lead['project']))
        except CheckSettingsFileError as exc:
            configured = False
            settings_error = str(exc)
        except ProjectCheckConfigurationError:
            configured = False
        items = terminal_items(questions, tasks, chats, lead['project'], configured, settings_error)
        for item in items:
            if item['id'] == detail_id and 'check' in item['actions']:
                item['revision'] = task_revision(db, item['task'])
        return {'chats': chats, 'selected': chat['id'], 'lead': lead, 'messages': messages,
                'usage': usage, 'queued': rows('SELECT chat,COUNT(*) count FROM lead_queue GROUP BY chat'),
                'tasks': tasks, 'activity': {m['chat']: m['text'] for m in activity},
                'questions': questions, 'inbox': items}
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


ACTIONS = {'answer': 'Answer decision', 'activity': 'Open agent Activity', 'configure': 'Configure project check',
           'check': 'Run check', 'review': 'Request independent review', 'dismiss': 'Dismiss notice'}


class InboxDetail(ModalScreen):
    BINDINGS = [('escape', 'close', 'Back to Inbox')]

    def __init__(self, item, lead):
        super().__init__()
        self.item = item
        self.lead = lead
        self.busy = False

    def compose(self):
        item = self.item
        with Vertical(id='inbox-dialog'):
            with VerticalScroll(id='inbox-detail'):
                title = clean(item['title'] + ' · ' + item['context'])
                yield Static(Text.assemble((title, 'bold'), '\n\n', clean(item['detail'])))
                yield Static('', id='action-status', markup=False)
            if any(a in item['actions'] for a in ('configure', 'check')):
                yield Input(placeholder='Check command and arguments', id='check-input')
            for action in item['actions']:
                yield Button(ACTIONS[action], id='inbox-' + action)
            yield Button('Back to Inbox', id='inbox-back')

    def action_close(self):
        if not self.busy:
            self.dismiss()

    @on(Button.Pressed)
    def choose(self, event):
        action = event.button.id.removeprefix('inbox-')
        if action == 'back':
            self.action_close()
        elif not self.busy:
            self.busy = True
            self.run_worker(self.apply(action))

    async def apply(self, action):
        status = self.query_one('#action-status', Static)

        def show_status(text):
            status.update(text)
            self.call_after_refresh(status.scroll_visible, animate=False)

        try:
            state = await asyncio.to_thread(read_state, self.app.root, self.lead, {}, self.item['id'])
            if self.app.lead_id != self.lead or self.item not in state.get('inbox', []) or action not in self.item['actions']:
                show_status('This item changed. Return to Inbox for current actions.')
                return
            if action in ('answer', 'activity'):
                self.dismiss((action, self.item))
                return
            if self.app.demo:
                show_status('Preview only. Open a project to take this action.')
                return
            if action in ('configure', 'check'):
                args = self.query_one(Input).value.strip()
                if not args:
                    show_status('Enter a check command and its arguments.')
                    self.query_one(Input).focus()
                    return
                command = '/feature-check ' + args if action == 'configure' else f"/verify {self.item['task']} {args}"
            elif action == 'review':
                command = f"/review {self.item['task']}"
            else:
                command = f"/dismiss {self.item['id']}"
            show_status('Working…')
            await asyncio.to_thread(background, self.app.root, self.lead, command,
                                    configuration_ids=self.item.get('members'),
                                    inbox_id=self.item['id'] if action in ('check', 'review') else None,
                                    inbox_revision=self.item.get('revision'))
            self.dismiss()
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            show_status(clean(str(exc)))
        finally:
            self.busy = False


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
    #back { width: 100%; }
    InboxDetail { align: center middle; }
    #inbox-dialog { width: 90%; max-width: 80; height: 95%; border: round $accent; padding: 0 1; background: $surface; }
    #inbox-detail { height: 1fr; }
    #inbox-dialog Button { width: 100%; height: 1; min-height: 1; border: none; }
    #inbox-dialog Button:focus { text-style: bold reverse; }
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

    def compose(self) -> ComposeResult:
        yield Static('Overseer', id='heading', markup=False)
        with Horizontal(id='workspace'):
            with Vertical(id='main'):
                yield Label('Chat with Lead', classes='section-title')
                yield ConversationLog(id='chat', wrap=True, min_width=1, markup=False, highlight=False, max_lines=5000)
                yield Select([('New message to Lead', 0)], allow_blank=False, id='decision-select')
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
                        yield Label('Messages and actions from the selected agent.')
                        yield Button('← All agents', id='back')
                        yield Static('Select an agent', id='agent-name', markup=False)
                        yield ConversationLog(id='agent-log', wrap=True, min_width=1, markup=False, highlight=False, max_lines=5000)
                    with TabPane('Inbox', id='questions-pane'):
                        yield Label('Project decisions and blockers first. Open an item for details and actions.')
                        yield OptionList(id='questions')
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
        if self.refreshing:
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
        selector.set_options([('New message to Lead', 0)] + [(f"Reply to #{q['id']}: {clean(q['summary'])[:90]}", q['id']) for q in decisions])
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
        options.set_options([(clean(option['label']), option['value']) for option in decision['options']] if decision else [])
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

    def render_conversations(self):
        if not self.state or not self.query('#chat'):
            return
        self.update_log('chat', self.lead_id, 'Lead')
        selected = next((c for c in self.state['chats'] if c['id'] == self.selected), None)
        if selected:
            self.query_one('#agent-name', Static).update(selected['name'])
            self.update_log('agent-log', self.selected, selected['name'])
        items = self.state['inbox']
        if items == self.question_content:
            return
        self.question_content = items
        listing = self.query_one('#questions', OptionList)
        previous = listing.highlighted_option
        listing.clear_options()
        for item in items:
            actions = ' · '.join(ACTIONS[a] for a in item['actions']) or 'View details'
            listing.add_option(Option(Text(clean(f"{item['title']} · {item['context']}\n{item['detail'][:120]}\n{actions}")),
                                      id=str(item['id'])))
        if previous and any(str(i['id']) == previous.id for i in items):
            listing.highlighted = listing.get_option_index(previous.id)
        if not items:
            listing.add_option(Option('No decisions or notices waiting.', disabled=True))

    @on(OptionList.OptionSelected, '#questions')
    async def inspect_inbox(self, event):
        lead = self.lead_id
        number = int(event.option.id)
        try:
            state = await asyncio.to_thread(read_state, self.root, lead, {}, number)
        except (sqlite3.Error, OSError) as exc:
            self.notify(clean(str(exc)), severity='error')
            return
        item = next((i for i in state.get('inbox', []) if i['id'] == number), None)
        if lead == self.lead_id and item and item['project'] == self.state['lead']['project']:
            self.push_screen(InboxDetail(item, lead), self.inbox_closed)

    async def inbox_closed(self, result):
        if result:
            action, item = result
            if action == 'activity':
                await self.open_agent(AgentCard.Open(item['activity_chat']))
            else:
                self.query_one('#decision-select', Select).value = item['id']
                self.select_decision(item['id'])
                self.action_compose()
        await self.refresh_state()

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
                    if widget_id == 'agent-log':
                        log.write(Text('Action', style='bold cyan'))
                        log.write(Text('Details hidden · Ctrl-R to show\n'))
                    else:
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
                style = 'bold green' if role == 'agent' else 'bold yellow' if role == 'error' else 'dim'
                if widget_id == 'agent-log':
                    label, style = {'agent': ('Agent reply', 'bold'), 'tool': ('Action', 'bold cyan'),
                                    'error': ('Failure', 'bold bright_red'), 'check': ('Check result', 'bold bright_magenta')
                                    }.get(role, (label, 'bold'))
                message.append(label + '\n', style=style)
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
    def send_message(self):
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
        self.sending = True
        target = self.lead_id
        draft_key = self.draft_key()
        original = text
        if self.decision_id:
            text = f'/answer {self.decision_id} {text}'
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
