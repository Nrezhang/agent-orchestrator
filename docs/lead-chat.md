# Talking with the Lead

Ordinary messages always start a new Lead request. You can ask about progress or
describe work in natural language. A pending decision does not silently turn your
next message into its answer.

When a decision needs you, the terminal main pane shows a selector above the
composer. Keep **New message to Lead** selected for unrelated requests, or select
the decision you want to answer. The question appears above the composer. If the
Lead supplied choices, select one or type your own response, then press Send.
Changing the selection preserves separate drafts for the new message and each
decision. Switch back to **New message to Lead** to use commands; text entered
while a decision is selected is always an answer, including text starting `/`.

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
