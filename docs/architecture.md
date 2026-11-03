# Architecture

`overseer` opens a curses console. The CLI, console commands, detached runners, watcher and read-only HTTP dashboard share one SQLite ledger in the user state directory. There is no cloud coordinator and no runtime framework dependency.

| Module | Responsibility |
| --- | --- |
| `store.py` | Schema, transactions, messages, ledger snapshots and aggregate usage |
| `skills.py` | Requested Skills CLI bootstrap, discovery, installation and concrete skill paths |
| `engine.py` | Lead planning, bounded dispatch, worktrees, Codex JSONL, resumption, evidence and recovery |
| `commands.py` | Slash commands shared by interactive and scripted use |
| `tui.py` | Conversation sidebar, composer, scrolling, Unicode clipping and background command jobs |
| `web.py` | Localhost read-only dashboard and JSON endpoints |
| `cli.py` | Global entry points, noninteractive commands and monitoring |

## Execution lifecycle

Project registration resolves the physical Git checkout and requires a commit. A unique database index permits one lead per project. Each chat reserves one active run before a detached Python runner starts. The runner starts `codex exec --json -`, supplies the prompt on stdin, records the emitted thread ID, messages, tool activity and usage, and later resumes the exact saved thread with `codex exec resume THREAD_ID --json -`. Successful completion requires both a zero process exit and a `turn.completed` event.

`/plan` parses the lead's final JSON and validates every skill before adding any tasks in a transaction. Plain lead messages and `/run` also queue those tasks. Dispatch atomically claims task slots; a maximum of three worker tasks can be preparing or running globally. Each task branches from the project's committed HEAD into a distinct retained worktree. Jobs in the queue are independent. The runner pumps the queue after it finishes; no terminal needs to remain attached.

Leads and reviewers run with a read-only sandbox. Workers run with workspace-write. The Codex approval policy is never for these noninteractive jobs. Skill content is provided on each turn. Worker prompts prohibit further spawning; Agent Orchestrator does not claim to enforce arbitrary behavior inside provider tools beyond the configured Codex sandbox.

## Task states

```mermaid
stateDiagram-v2
    [*] --> planned: validated skill assignment
    planned --> queued: automatic dispatch
    planned --> preparing: manual dispatch
    queued --> preparing: slot available
    preparing --> running: isolated worker started
    running --> needs_review: successful turn
    running --> blocked: failure or question
    blocked --> running: resume worker
    needs_review --> running: follow-up work
    needs_review --> verified: matching check + QA pass
    verified --> needs_review: source fingerprint changed
```

Check records include command argv, output, exit code, HEAD and source fingerprint. Review records include a reviewer chat, pass/fail, HEAD and fingerprint. Review instructions name the task's original base commit so committed worker changes are reviewed too. A verified task needs the latest check and latest review to agree with the current code. A failed check, findings, incomplete provider turn or changed source never certifies it. Fingerprints include the tracked binary diff and untracked file contents, excluding ignored files. External state and ignored artifacts require appropriate check design.

## Failure and persistence

SQLite uses WAL, foreign keys, one active-run index per chat and one-lead index per project. Dead runner recovery marks runs interrupted, blocks associated tasks and adds an inbox item. It does not kill possibly recycled PIDs, delete worktrees or lose chat history. A runner PID is only used for liveness; run `overseer recover` after a crash, then inspect and resume the chat. Recovery does not resume interrupted model work automatically.

Private state and full prompts remain local to the user's data directory and Codex's own session store. The HTTP dashboard binds to 127.0.0.1, validates Host headers, sends no CORS permission, uses textContent for agent output and has no mutation endpoints.
