# Architecture

`overseer` opens a Textual console. The CLI, console commands, detached runners, watcher and read-only HTTP dashboard share one SQLite ledger in the user state directory. There is no cloud coordinator. Textual 8 provides the terminal widgets; the engine remains standard-library-only.

| Module | Responsibility |
| --- | --- |
| `store.py` | Schema, transactions, messages, ledger snapshots and aggregate usage |
| `skills.py` | Requested Skills CLI bootstrap, discovery, installation and concrete skill paths |
| `engine.py` | Lead planning, bounded dispatch, worktrees, Codex JSONL, resumption, evidence and recovery |
| `commands.py` | Slash commands shared by interactive and scripted use |
| `textual_ui.py` | Textual editor, tabs, agent cards, asynchronous ledger reads and background command jobs |
| `tui.py` | Shared presentation helpers, command execution adapter and legacy renderer tests |
| `web.py` | Localhost read-only dashboard and JSON endpoints |
| `cli.py` | Global entry points, noninteractive commands and monitoring |

## Execution lifecycle

Project registration resolves the physical Git checkout when present, otherwise the selected directory; opening does not require a commit. Lead turns in folders without a commit are recorded with kind `workspace`, need no skill, and run Codex with `read-only` and `--skip-git-repo-check`. They inspect and discuss plans without editing files or importing task plans. This mode is fixed for the duration of a turn; subsequent turns detect a newly created commit and resume the repository workflow. Explicit planning and worker dispatch require a commit. A unique database index permits one lead per project. Each chat reserves one active run before a detached Python runner starts. The runner starts `codex exec --json -`, supplies the prompt on stdin, records the emitted thread ID, messages, tool activity and usage, and later resumes the exact saved thread with `codex exec resume THREAD_ID --json -`. Successful completion requires both a zero process exit and a `turn.completed` event.

Lead requests use up to six model turns: a response can answer directly, request up to four skill searches/installations, or produce a task plan. Skill actions run through the operator's bounded Skills CLI wrapper, installing all downloads in the shared Agent Orchestrator checkout (or a shared state directory for packaged installs). Explicit commands and automatic installs share a file lock. All projects resolve skills from that collection first and global user folders second. Repository content remains read-only for the lead. Its final task plan includes shared contracts so independent workers can start from the same HEAD. Empty answer plans do not create inbox blockers; explicit questions do.

`/plan` parses the lead's final JSON and validates every skill before adding any tasks in a transaction. Plain lead messages and `/run` queue only tasks created by that request, and record an automatic review assignment per task. The queue pump starts each review once its worker finishes. Review attempts are claimed transactionally. A scoped worker repair schedules fresh review. Dispatch atomically claims each task once; all ready independent tasks may run concurrently. Each feature task branches from its frozen base into a distinct retained worktree. Plans declare expected files or directory prefixes. Tasks in the same feature that overlap wait for earlier verified tasks and inherit their commits. Overlapping features acquire merge dependencies before dispatch. Older tasks without declarations retain their existing scheduling. The runner pumps the queue after it finishes; no terminal needs to remain attached.

Repository leads and reviewers run with a read-only sandbox. General workspace turns are also read-only; only workers implement changes. Workers run with workspace-write. There is no concurrency cap, task-count cap, or model-run deadline. One active run per conversation and atomic task/review claims prevent duplicate execution. Native Codex multi-agent spawning remains disabled; only the lead's bounded planning loop creates worker tasks. Skill commands have separate 120-second timeouts; at most four occur per preparation round. The Codex approval policy is never for these noninteractive jobs. Skill content is provided on each turn. Worker prompts prohibit further spawning; Agent Orchestrator does not claim to enforce arbitrary behavior inside provider tools beyond the configured Codex sandbox.

## Task states

Role policy is loaded from state-directory `models.json` at the start of each run.
Lead reasoning defaults to high and worker and reviewer reasoning to medium. Model
IDs remain inherited from Codex unless explicitly configured. The engine validates
the settings and passes model/reasoning overrides to both new and resumed Codex
sessions. The transcript records the requested policy. Explicit models use their
own configured pricing entry; missing prices remain unknown.

The planner assigns tasks to feature records in a single transaction. Verified member commits feed a dedicated integration worktree with its own check and independent review. A reviewable committed implementation can publish an early draft PR. Certification of the complete combined revision permits pushing the final revision and marking that same PR ready. See [feature delivery](features-publishing.md).

```mermaid
stateDiagram-v2
    [*] --> planned: validated skill assignment
    planned --> queued: automatic dispatch
    planned --> preparing: manual dispatch
    queued --> preparing: dispatch claimed
    preparing --> running: isolated worker started
    running --> needs_review: successful turn
    running --> blocked: failure or question
    blocked --> running: resume worker
    needs_review --> running: follow-up work
    needs_review --> verified: matching check + QA pass
    verified --> needs_review: source fingerprint changed
```

Check records include command argv, output, exit code, HEAD and source fingerprint. Review records include a reviewer chat, pass/fail, HEAD and fingerprint. Review instructions name the task's original base commit so committed worker changes are reviewed too. A verified task needs the latest check and latest review to agree with the current code. A failed check, blocking findings, unavailable verification, incomplete provider turn or changed source never certifies it. Reviewers receive the matching recorded check command, interpreter, output, revision and fingerprint. Informational notes are separate from code defects. The reviewer can report blocked verification without requesting a code repair. Fingerprints include the tracked binary diff and untracked file contents, excluding ignored files. External state and ignored artifacts require appropriate check design.

## Failure and persistence

SQLite uses WAL, foreign keys, one active-run index per chat and one-lead index per project. Dead runner recovery marks runs interrupted, blocks associated tasks and adds an inbox item. It does not kill possibly recycled PIDs, delete worktrees or lose chat history. A runner PID is only used for liveness; run `overseer recover` after a crash, then inspect and resume the chat. Explicit recovery continues to preserve user-interrupted work. Persisted workflow retries separately resume malformed reviews and recognized transient provider failures with bounded backoff. Retry counters survive process restarts and do not spend the implementation repair budget. A detached maintenance process services pending retries and merge dependencies while no terminal is attached. Exhausted implementation repairs receive a scoped Lead triage turn for the current evidence before requesting human direction. A repeated unchanged blocker does not get unlimited triage turns.

A composer submission captures its recipient, text, and ordered images before background delivery. Before enqueueing, Overseer copies each file to a private attachment directory, then uses Pillow to verify its format and decode its frames before accepting the submission. Queue and run records store the original filename and state-relative path in an ordered JSON array, defaulting to an empty array for older records. Run reservation transfers the references in the same transaction that consumes the queue entry. The run keeps the queue entry through stdin write and close. On the first Codex turn or item event, the runner clears the saved submission and closes its decision in one transaction. Worker decision submissions also store the originating chat and question ID, so retry resumes the worker or reviewer that asked. Failed launches and interrupted runners with a pending copy restore the original queue entry and a retry action in the original chat. Each decision tracks the queue ID of its reply. A failed reservation releases an open decision for correction. Once a reply is accepted, only its queue ID can retry delivery. Rejected submissions release image copies that have no queue or run record. Pending queue counts and automatic delivery exclude failed entries. The runner supplies one native `--image` argument per file on the first Codex invocation of that run, including when resuming a thread. The prompt stays on stdin.

Private state and full prompts remain local to the user's data directory and Codex's own session store. The HTTP dashboard binds to 127.0.0.1, validates Host headers, sends no CORS permission, uses textContent for agent output and has no mutation endpoints.

## Agent questions

`lead_questions` persists worker/reviewer questions and their routing state. The queue pump claims pending questions after the source agent stops; a `mediate:QUESTION_ID` turn uses the existing project lead and its user/agent history plus the task scope. Only one turn can run on the lead at once. Ordinary answers resume the original agent thread; reviewer resumes retain their review task kind and fingerprint checks. Human decisions become inbox items on the lead and accept replies from the main composer (or `/answer` for numbered decisions). The refined decision question is included when resuming the agent. Three answered questions per agent bound automatic handoffs; further questions escalate. Failed/interrupted mediation also escalates. Reply runs are linked to question records in the same transaction as run reservation; recovery reconciles orphan handoffs and closes an answered decision without spawning a duplicate reply. These handoffs do not spawn nested agents or create new implementation tasks.

## Terminal task inspection

Tasks optionally store `definition_of_done` separately from the full prompt. Existing databases migrate with an empty default; the UI explicitly labels missing criteria instead of inventing them. Plan imports validate this field and worker/reviewer prompts include it. The terminal's inspector uses the worker task for reviewer context, recorded check/review evidence, and visible messages/tool output for approach and progress. UI polling reads the ledger without hashing worktrees. Verified states are labeled as recorded; `/tasks` or CLI status revalidates evidence against current files. The main composer targets the selected project's Lead; per-project drafts survive agent navigation. Narrow terminals switch panes rather than squeezing both below readable widths.

The terminal uses an equal split at 100 columns and stacks the panes below that width. Textual owns input editing, paste, focus, mouse events and scrolling. The launcher chat determines the initial project. The Project selector switches the Agents, Activity and Inbox tabs to the destination project and selects its Lead. Opening an agent leaves the composer routed to that project's Lead and preserves per-project drafts.

A 500 ms timer reads a consistent SQLite snapshot through a read-only connection on a worker thread. The UI never hashes worktrees. Message revisions avoid loading unchanged transcripts; logs and cards update only when their content changes. Transcript views show the most recent 150 messages and keep at most 5,000 rendered lines. Typing does not query the ledger or rebuild history. Background polling skips an in-flight refresh, while completed user actions and navigation wait for a fresh snapshot so delivered decisions leave Inbox immediately. Commands execute through the existing adapter on a worker thread with a separate Store connection. The checkout installer creates a private virtual environment, and its launcher uses that interpreter from any working directory.

## Inbox and usage presentation

Explicit planner questions carry an inbox category; mediated decisions retain
their `lead_questions` association. Both are protected from dismissal and accept
a targeted reply from the decision selector or the numbered answer command. Review reminders, QA findings,
failures and legacy prose remain notices with full evidence available. The terminal
groups missing-check notices by project. New task-specific blockers record their
task ID, and QA notices retain the original findings array. Older QA notices
look up matching reviewer output when opened and otherwise display the original
notice. QA notices identify a running repair and its worker in the Inbox list and details. Inbox actions reread the ledger and use the existing command handlers, including attachment retries to the recorded recipient. Decision replies remain pending until provider turn activity confirms delivery. Counts use
the selected project; task verification status is separate from agent execution.

Usage bars aggregate recorded tokens and priced-run coverage across projects.
Account quota reads stay behind `engine.py`: a bounded read-only Codex app-server
request runs in a background thread with an in-memory one-minute cache. It creates
no model turn and reads no credential files directly. Failed refreshes retain
explicitly stale values; missing values are unavailable. Tests fake the provider.

## Shared graph presentation

`graph.py` orders recorded parent relationships for terminal and browser views. Parents always precede children; active siblings come first. Missing parents and cross-project links become roots, cycles are cut, and traversal is iterative. The presentation never invents task dependencies or changes dispatch order. The terminal caps indentation so deep descendants remain reachable.

The localhost snapshot additionally supplies a `graph` array with `graph_parent`, `graph_depth`, and a capped latest tool/agent activity string. Browser Graph, Board and inbox filter by project; selecting a card opens the same stored Codex transcript used by the terminal. Polling preserves selected cards and avoids rebuilding unchanged transcripts. Browser mutations remain disabled. `web --demo` owns a temporary synthetic ledger and never calls a provider.

## Terminal summary presentation

Command events retain available exit codes and provider status in the ledger, including commands with empty output. File-change events retain their status and error details, which remain visible alongside changed paths in both activity modes. MCP tool events identify the server and tool and retain available status and error details. Textual formats ordered ledger messages at display time. Both conversations show full replies and literal user text. Structured plans, questions and review verdicts become readable text. Ctrl-R expands activity details, including successful check output. Transcript caches include the output mode. Cards omit skill identifiers and repeated project names, preserve recorded parent relationships, and use brief agent summaries instead of raw tool output. Review failures remain visible as “Changes needed.”

Activity logs render only after their tab is visible and has a usable content width. Transcript cache keys include that width, so reopening tabs and resizing rewraps the original messages instead of retaining zero-width wrapping. Tree gutters show sibling continuation and final-child branches based on normalized parent relationships; gutter heights follow the cards, including their spacing. Deep paths display their last four branch levels while each card retains its explicit parent label. ANSI escape sequences are removed before control-character filtering so installer colors do not leak into chat as escape-code fragments.

ConversationLog extends RichLog with Textual selection offsets, selection extraction, and visual highlighting while preserving styled messages. Updates to a selected conversation wait until selection clears, and changing the selected agent clears old selection coordinates. Ctrl-C uses the screen selection; the editor retains its own copy shortcut. Clipboard writes use Textual's terminal protocol and, on macOS, an asynchronous pbcopy process with a timeout. Tests mock clipboard writes and use synthetic text. Outgoing messages have bordered, tinted panels; delegated prompts say “Instructions” rather than attributing them to the user.
