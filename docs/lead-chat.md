# Talking with the Lead

Press Enter in the Lead composer to answer an open question in the current
project. Enter checks the ledger for newly opened questions even before the
next screen refresh. Type a free-text reply, a suggested label, or its number (starting at
1). For example, “yes, separate PRs” approves a proposed split. The chat
records the question, the answer value, and what happened. An unrelated
request goes into the normal Lead queue. Notices and verification reminders
are excluded from reply matching.

When the destination is unclear, even with one open question, choose the intended question or
**New message to Lead**. For example, if `2` could be a retry count or an
option number on a split proposal, the composer shows both questions.
A phrase such as “Prevent duplicate worker dispatch” could be a requested pull
request title or a new task. Choose where to send it, or press Escape to keep editing.
If a question offers alternatives such as public or private, name your choice.
A bare “yes” prompts for clarification. Choosing a question that has already
closed leaves the reply unsent.

You can still select a decision above the composer before typing. The full
question and any suggested choices appear there. Each decision has its own
draft. Switch back to the main message draft to use commands. Text entered
while a decision is selected is always an answer, including text starting
with `/`. Use `/run REQUEST` to explicitly send a new implementation request
or `/plan REQUEST` for planning only.

You can also answer explicitly with `/answer NUMBER TEXT`. For a decision with
choices, `/answer NUMBER 2` sends the second choice. The browser lists the same
choices but remains read-only; submit through the terminal.

## Messages while the Lead is working

Messages sent while a Lead turn is active are stored in SQLite and run in arrival
order after that turn. They survive closing the terminal. The composer shows how
many messages are queued. A queued request is a later turn, not an interruption
of the current model run. A failure to start is preserved in the inbox with the
original request for deliberate retry.

Explicit answers to Lead decisions are also saved before the decision is closed.
Worker decisions resume their waiting worker through the existing Lead handoff.

## Clear a view or start fresh context

- `/clear` hides earlier Lead messages from the terminal and browser conversation
  view. It keeps the Codex thread, so the Lead still has its existing context.
- `/reset` hides earlier Lead messages and drops the saved Codex thread ID. The
  next request starts a new Codex conversation. It refuses while the Lead has
  running or queued work.

Neither command deletes history, tasks, branches, checks, reviews, decisions, or
queued messages. Historical messages remain in the local ledger; reset does not
reset the project or discard workers. These controls apply only to the Lead.

## Feature controls

`/features` lists feature states, member tasks, blockers, and PR links. Configure
the project check once with `/feature-check COMMAND [ARGS]`; this stores the
command without executing it. After resolving an integration or publication
blocker, `/feature-retry FEATURE_ID` explicitly retries that feature. Ordinary
progress, check, review, and repair requests can also go through the Lead.
