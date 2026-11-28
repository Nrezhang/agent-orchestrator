# Agent Orchestrator

**Run `overseer` in any project folder. Describe the work. Follow every agent's conversation in your terminal.**

Agent Orchestrator is a local control center for a lead and a team of Codex coding agents. It keeps projects, chats, tasks, skill assignments, branches, checks, reviews, questions and usage in one persistent ledger. The terminal UI takes its cues from Codex CLI: a conversation, a composer, visible tool activity and keyboard navigation, with the Lead conversation beside a colored agent workspace.

```text
 OVERSEER / launchpad
 Chat with Lead                 │ Your team / 2 working
 Tell Lead what you want        │ Click an agent to open
                                │ ┌ Selected · Enter to open ─────┐
 Lead                           │ │ Build the navigation         │
 I've assigned the design       │ │ Working                      │
 and navigation work.           │ │ Assigned by: Lead            │
                                │ │ Checking keyboard access     │
 You                            │ └──────────────────────────────┘
 Keep it easy to use.           │
                                │ ┌──────────────────────────────┐
 Message Lead:                  │ │ Review the design            │
 What would you like to do?     │ │ Changes needed               │
 Enter to send · Tab to agents  │ └──────────────────────────────┘
 Ctrl-R activity detail · Ctrl-L message Lead · Ctrl-Q exit
```

The terminal uses [Textual](https://textual.textualize.io/) for its multiline editor, clickable tabs, scrollbars, focus, and agent cards. Both conversations show complete replies, including paragraphs and indented code. Agent cards show the task, status,
assignment and latest summary without skill names or raw JSON. Click a card or press
Enter to read its conversation; Escape returns to the team. **Ctrl-R** expands activity details in both panes. For example, a check shows `Passed: python check.py`; Ctrl-R reveals its recorded output. A failed check shows its exit code and output immediately. Messages stay intact in local history. Your messages appear in blue-backed bordered panels labeled “You → Lead”; agent replies have their own speaker heading. Worker task prompts are labeled “Instructions” to avoid attributing delegated work to you. The message box always talks
to Lead; typing there does not send messages directly to workers.


## Install once, use from any folder

Requirements: macOS or Linux, Python 3.9+, Git, Node.js/npm for skills, and an installed, signed-in [Codex CLI](https://developers.openai.com/codex/cli/). No API key is stored by Agent Orchestrator. Codex uses its own authentication and configured model.

Clone this repository, then run its installer:

```sh
./scripts/install
```

The installer creates a private `.venv`, installs Textual and Overseer there, and links `overseer` into `~/.local/bin`. If that directory is not already on PATH, add this to your shell configuration and open a new terminal:

```sh
export PATH="$HOME/.local/bin:$PATH"
```

Alternatively, install the Python package with `pipx install .`, or activate the checkout environment with `source .venv/bin/activate` and use `python3 -m agent_orchestrator`. The `agent-orchestrator` package entry point is an alias for `overseer`.

```sh
cd /path/to/a/project
overseer
```

You can open any existing folder. The Lead only inspects, plans, delegates, and handles questions. It never edits project files. Before the first Git commit it can discuss the work, but worker dispatch requires an initialized repository with a commit.

Feature dispatch requires a Git repository with at least one commit. After that first commit, subsequent lead messages use the skill-based plan-and-dispatch flow below. Commit or stash changes before dispatch. Workers start at the feature’s recorded base commit.

## First project

Run `overseer` and describe what you want. The lead answers inspection questions directly. For implementation requests it inspects the project, establishes shared architecture and interface contracts, finds and installs appropriate skills, creates specialist tasks, and starts workers in separate worktrees. You can select each worker conversation in the agent workspace to follow its tools and progress. Independent QA reviewers appear after workers finish.

Configure a project check in the Lead composer, such as `/feature-check python3 -m unittest discover -s tests`, and sign in to GitHub CLI for publication. A main-chat request goes to the Lead planner first. For one user-facing outcome, workers can start automatically after the Lead records the feature plan, even when it needs several workers. For example, dashboard search can include both API and UI tasks. If the Lead proposes separate PRs, it shows their titles and acceptance criteria and waits for your decision before starting the work. To request a split directly, say “Build Search and Export as separate features.” Each feature combines its workers’ committed changes, runs the configured check on the combined tree, and receives an independent review before Overseer opens its PR. Ask the Lead for progress or use `/features` to see the links.

Skill discovery and installation happen automatically when needed. Overseer installs them in the Agent Orchestrator checkout so every project can reuse them. A packaged installation without a checkout uses the shared `skills/shared/` directory under Overseer state. Set `AGENT_ORCHESTRATOR_SKILLS_ROOT` to an absolute directory to select a different shared location. Node.js/npm and network access are needed for missing skills. The lead evaluates sources before selecting them; installations and source paths remain in the local ledger. `/setup` still installs the optional example presets, and `/skills` lists available skills.

Use `/plan REQUEST` to prepare a plan without dispatching workers, or `/report` for a progress assessment. `/plan` may discover and install skills. Independent work runs concurrently; implementation steps that need each other's changes are grouped in one task with shared contracts specified by the lead.

Each worker gets a separate `orchestrator/t-…` branch and worktree. Closing the console leaves running agents and their task queue alive. Reopen `overseer` from a project folder to see that project’s team.

Try the UI without installing skills, calling a model or changing a project:

```sh
overseer demo
overseer demo --snapshot
```

## Every worker has an assigned skill

The lead uses `find-skills` to select skills by task. A role label such as “designer” is insufficient: dispatch requires a real, readable installed `SKILL.md`. Its name and source path are recorded with the task and chat, and its content is passed to the agent at the start of every turn. Agents are instructed to follow skill references and project instructions. Workers are instructed not to spawn further agents; all orchestrator-created workers and reviewers have a recorded skill assignment.

The default presets are examples, not a fixed team structure:

| Specialty | Skill | Source |
| --- | --- | --- |
| Lead / discovery | `find-skills` | `vercel-labs/skills` |
| Design | `frontend-design` | `anthropics/skills` |
| React frontend | `vercel-react-best-practices` | `vercel-labs/agent-skills` |
| QA | `verification-before-completion` | `obra/superpowers` |

Discover and install additional specialties for your actual project:

```text
/find python testing
/install https://github.com/OWNER/REPOSITORY SKILL_NAME
/skills
/task SKILL_NAME Specific task and acceptance criteria
```

Overseer looks in the shared collection first (`.agents/skills` and `.codex/skills`), then in your global folders (`~/.agents/skills` and `$CODEX_HOME/skills`, which defaults to `~/.codex/skills`). Every project sees the same catalog. Explicit `/install`, `/bootstrap`, `/setup` and automatic installs all download into the shared collection through `npx skills`. A fresh clone starts with an empty collection and downloads missing skills as needed. Search results need a source/quality review before installation, following `find-skills` guidance. The lead can request bounded skill searches and installations, which Overseer executes through `npx skills`. Automatic sources must be HTTPS GitHub repositories and include a selection rationale. Search/install failure becomes a concrete inbox blocker.

## Terminal controls and commands

The terminal splits equally down the middle at 100 columns or wider. The left pane is always the Lead chat and a multiline message editor. Enter or Send submits your message; Shift-Enter adds a new line (where supported by the terminal), and pasted line breaks are preserved. Ctrl-L focuses the editor. Selection, deletion, paste, undo, and cursor movement use Textual's text editor.

Drop local PNG, JPEG, GIF, or WebP files into the message editor. Terminals on macOS and Linux can send a drop as a paste containing absolute paths (including single-quoted, double-quoted, or backslash-escaped spaces) or percent-encoded local file URIs such as `file:///tmp/screen%20shot.png` and `file://localhost/tmp/screen.png`. Apostrophes in bare file URIs are literal filename characters. Separate multiple paths with spaces or newlines. Mixed prose and paths paste as ordinary text, as do file URIs containing invalid UTF-8 bytes. Each pending filename has a Remove action you can click or select with Tab, the arrow keys, and Enter. Images stay with the project or decision draft. Sending checks the files and copies them into the private state directory under `attachments/` so the queue can deliver them after a restart. A submission can contain up to 32 MiB of image files, 256 frames, and 64 million decoded pixels summed across all frames. Exceeding a limit keeps the draft available for editing. The transcript shows the original filenames. You can reply to a free-form decision with an image alone. If delivery fails before Codex reports turn activity, the Inbox tab shows a `/retry QUEUE_NUMBER` command. Run it in the original Lead chat after correcting the problem to send the saved text and images to the original recipient, including the worker or reviewer that asked a decision question. Accepting a corrected decision reply disables retries of earlier replies to that decision.

The Project selector opens on the launcher’s project. Click it, or focus it with Tab and press Enter, then use the arrow keys and Enter to choose a registered project. Switching projects selects its Lead and updates the team, working count, chat, Inbox, and reply target together. The composer is read-only while the destination project loads. Each Lead message and decision reply keeps its own draft during navigation. If a send fails while you have a newer draft, return to the original Lead or decision and choose **Retry unsent** to resend the earlier message. The usage bar totals all projects.

The right side has Agents, Activity, and Inbox tabs. Agent cards form a connected tree: branching lines connect the Lead to workers and each worker to its reviewers. Each card labels its role and has a matching left border: violet for Planner, cyan for Implementer, and amber for Reviewer. Focused and selected cards have a heavy outline, and the selected card is labeled “Selected”. Each worker shows its active reviewers or its most recent review, with the first finding or a progress update on the card. Click **Show earlier reviews** or focus the count with Tab and press Enter to expand the history. Open any review card in Activity for its findings and conversation. Click a card or focus it with Tab and press Enter to open Activity. Escape or All agents returns to the cards. Tab and Shift-Tab move keyboard focus; mouse wheels and scrollbars navigate long panels. Ctrl-R toggles additional activity details. Replies remain fully readable in either mode. Drag across text in either conversation to highlight it, then press Ctrl-C to copy (including native clipboard support on macOS). New messages wait to display while that conversation has a selection; click to clear the selection and resume updates. Activity shows the latest 150 messages and includes the review card’s update if it is older and still visible after the last clear. The display buffer holds 5,000 lines. Full history remains in the ledger. Activity follows the selected agent. Entries carry text labels for agent replies, actions, check results and failures in both color and monochrome.

The same status appears in Activity. Ready uses the default text color, Working is blue, and Turn finished is green. Turn finished means the agent ended its current turn. A finished worker pending review shows Awaiting review in amber. Verified (recorded) in teal reflects verification evidence in the ledger. Failures and blockers appear in red, including Changes needed for a reviewer with a failed verdict. Selecting a card preserves its status text and color.

Inbox shows open items for the selected project, with decisions and blockers first. Focus the list and use the arrow keys and Enter, or click an item. Page Down and End scroll through full details, including individual QA findings and their recorded severity when available. Answer decision opens the targeted Lead composer and preserves your other drafts. If two reviewers answer the same Lead decision, only the first accepted reply enters the queue. Missing or invalid project check commands share one configuration entry listing the affected tasks. If checks.json cannot be read as a JSON object, Inbox shows the file error and asks you to repair or restore it. The first reviewer to save the missing check sets its command. If a task notice is dismissed while the dialog is open, reopen the group to see which tasks still need configuration. Dismissing a configured group closes all its notices together after rechecking the command and group membership. To deliberately replace the command later, use `/feature-check COMMAND` in the Lead chat. Run check executes a task check, and Request independent review uses the assigned QA skill, including the owning feature’s skill for manual plans, falling back to verification-before-completion for unassigned tasks. Both actions recheck the open Inbox item and task state when reserving work. If a worker completes another run or QA records a new verdict, reopen the item before acting. Retry saved message resends a failed queued message and its attachments to the recorded recipient. Open agent Activity follows a running repair worker or opens the reporting agent’s transcript for a failure. Once a mediated answer is in progress, the decision stops accepting replies. Escape returns from details to Inbox.

Below 100 columns the panes stack vertically. Ctrl-Q closes the UI while detached agents continue. Ledger polling and command execution run off the UI thread. Unchanged conversation widgets are not rebuilt during typing or polling. Use /help for commands and /tasks to recheck verification evidence.


Commands can also run from another terminal or project folder:

```sh
overseer open /path/to/project
overseer status --json
overseer chats
overseer send CHAT_ID '/report'
overseer plan 'Implement project search' --project /path/to/project
overseer task list
overseer task show TASK_ID
overseer verify TASK_ID -- python3 -m unittest discover -s tests
overseer review TASK_ID
overseer inbox
overseer inbox --answer 3 'Keep archived projects hidden by default.'
```

## Verification and human decisions

Automatic requests queue one independent QA review per completed worker. Review findings go to the inbox; a failed review does not trigger unlimited repair attempts. Explicit check evidence is still required to certify a task.

A worker's “done” or “tests passed” statement always remains **needs_review**. A successful Codex turn and exit code do not certify a task. The inbox conservatively flags every worker completion for evidence review, including unsupported success prose. It is not a natural-language claim classifier.

A task becomes **verified** only when an explicit check exits zero and an independent reviewer reports a valid pass with no findings. Both records must match HEAD and a fingerprint of the current tracked diff and untracked file contents. Later edits invalidate the evidence when status is read. Checks that change source files fail certification; rerun after generated output is stable. Ignored files and external state are outside the fingerprint, so verification still depends on meaningful checks and reviewer judgment.

Workers and reviewers may return `{"question":"…"}`. The lead handles these first, using the original user vision, prior decisions and task scope. Ordinary engineering questions are answered automatically. Decisions requiring user preference or authorization appear in the Lead chat. Select the decision above the composer and answer it, or use `/answer NUMBER TEXT`. After three answered questions from the same agent, further questions escalate to the user to prevent an autonomous question loop. Failed mediation also surfaces in the Lead chat.

The header's inbox count includes errors and pending reviews, not only decisions. `/inbox` lists them; `/dismiss NUMBER` clears stale informational items. Active decisions and required verification cannot be dismissed. `/answer` cannot override verification requirements.

Workers use Codex workspace-write access. Leads and reviewers use read-only access. The project check you configure runs locally against the worker and combined code with your user permissions. Use a trusted repository and choose a check that exercises the feature. The engine publishes the verified feature branch to its GitHub origin. You choose when to merge the PR.

## Execution limits

### Models and reasoning

The Lead is the planner and coordinator; there is no additional hidden planner
agent. The Lead defaults to `high` reasoning. Workers and reviewers default to
`medium`. All roles inherit Codex's model unless overridden.
To select models by role, create `models.json` in the Overseer state directory:

```json
{
  "lead": {"model": "YOUR_PLANNING_MODEL", "reasoning_effort": "high"},
  "worker": {"model": "YOUR_EXECUTION_MODEL", "reasoning_effort": "medium"},
  "reviewer": {"reasoning_effort": "medium"}
}
```

Replace the placeholder model IDs with models available to your Codex account.
Omit a `model` field to inherit Codex configuration. Policies reload on the next
new or resumed run; they do not change an already running process. The requested
policy appears in the transcript. Invalid settings or unsupported model/effort
combinations surface as blockers. Overseer does not guess model availability or
automatically trade quality for price.

Overseer imposes no worker/reviewer concurrency cap, total-agent cap, task-count cap, or model-run time deadline. All ready independent tasks can dispatch. To prevent endless autonomous preparation, the lead gets at most six model turns for planning and skill discovery, with at most four skill actions per round. Individual Skills CLI commands retain their two-minute timeout; explicit verification commands retain their five-minute timeout.

Codex native multi-agent spawning is disabled for every run, and prompts prohibit spawning additional agents. These are limits on Overseer-managed runs and native Codex subagents, not an OS-wide process quota. Failed runs and reviews stop with inbox evidence; there is no automatic infinite retry or repair loop. Resume deliberately after inspecting the blocker.

## Browser and local monitoring

```sh
overseer web --port 4780
# Open http://127.0.0.1:4780

overseer watch --notify
```

The browser shows all chats, messages, skills, task states, usage and inbox items from the same database. It is read-only and binds only to localhost. Use the terminal to send messages and decisions. The watcher detects interrupted runners and reports new inbox items, with native notifications on macOS and `notify-send` on Linux when available. Notifications may contain task names/questions. See [local services](docs/services.md) for starting monitoring at login.

## Persistence and usage

Global state is in `$AGENT_ORCHESTRATOR_HOME`, otherwise `$XDG_DATA_HOME/agent-orchestrator`, otherwise `~/.local/share/agent-orchestrator`. It contains `orchestrator.sqlite3`, `logs/`, and `worktrees/`. SQLite WAL supports simultaneous consoles, detached runners and the browser. Chats record Codex thread IDs for explicit resumption. Conversations and tool output are stored locally and may contain project information.

Usage reports input, cached-input and output tokens from Codex events, cumulative agent runtime, and cumulative age of currently open inbox items. Concurrent agents' runtimes overlap; inbox waiting is item-time, not wall-clock time. Missing cost rates appear as `null`, never a made-up zero. To estimate costs for a single configured model, create `rates.json` in the state directory with your per-million-token rates:

```json
{"input": 0.0, "cached_input": 0.0, "output": 0.0}
```

Replace those example zeros with your actual rates. Rates apply to future runs, and the ledger reports how many runs were priced. It is not a subscription bill; flat rates cannot accurately price mixed models.

For explicitly configured models, provide matching rate entries instead of using
one price for different models:

```json
{"models": {"YOUR_MODEL_ID": {"input": 1.0, "cached_input": 0.1, "output": 2.0}}}
```

These numbers illustrate the format, not actual prices. Explicit models without
a matching entry remain unpriced. Flat rates remain supported for the inherited
Codex model. Pricing changes do not retroactively price old runs.

The terminal bottom bar and browser footer show global recorded token usage and
estimated cost, including partial pricing coverage. Account capacity is distinct
from those local totals; unavailable provider limits must not be interpreted as
unlimited capacity or a zero remaining balance.

Account limits come from Codex's read-only `account/rateLimits/read` app-server
method, using its existing authentication without starting a model turn. Both
interfaces refresh a background cache at most once a minute and show reported
remaining percentages; the browser also shows reset times. These are account-wide windows, not this
project's budget. Unsupported accounts/CLI versions and network failures show
unavailable limits; previously fetched values are marked stale on refresh failure.

Inbox notices are not all human decisions: verification reminders, QA findings,
and run failures can remain after an agent stops. Agent counts describe running
conversations; task review status describes whether work is acceptable.

The [feature workflow](docs/feature-workflow.md) covers publication, follow-ups and recovery. For a fresh conversation, use `/clear` to clear the visible Lead history or `/reset` to start a new Lead thread. The local dashboard lists projects you previously opened with Overseer on this machine. Both commands preserve those project registrations and their tasks.

## Development

```sh
python3 -m unittest discover -s tests -v
python3 -m compileall -q agent_orchestrator tests
python3 -m agent_orchestrator demo
```

Tests create temporary Git repositories, installed skill fixtures and a fake Codex executable. They exercise detached processes, worktrees, resumption, skill requirements, checks, reviews, pricing and stale evidence without model calls. A live Codex account and network are required to verify provider behavior. See [architecture](docs/architecture.md), [design and skill choices](docs/design.md), and [contributing](CONTRIBUTING.md).

MIT licensed. This is an independent implementation, not an official OpenAI or Vercel product.

## Publish your checkout

After committing your changes and signing in with `gh auth login`, run `./scripts/publish` to create a new public `agent-orchestrator` repository on your GitHub account and push it. Use `./scripts/publish --private` for a private repository. The script refuses to replace an existing origin remote or publish uncommitted files.

If your repository was already created with only an initial README, run `./scripts/publish --existing`. It preserves that initial commit, merges the complete local implementation with the local README taking precedence, and pushes `main`. It refuses this automatic merge if the remote contains anything beyond that single initial README commit.

## Agent graph and local browser

Overseer uses Agent Desk as a visual and architectural reference: connected cards represent recorded Lead → worker → reviewer relationships. The implementation uses Overseer's Codex engine and SQLite ledger; it does not run Agent Desk's Claude dispatcher.

Run `overseer` for the terminal Lead chat and agent workspace. The two halves stay equal on wide terminals. Cards are grouped by parent with connector rails, active siblings first, visible status, skill and latest activity. Click or press Enter to open activity, and Esc to return. The Lead only coordinates; workers implement.

Run `overseer web` to monitor your real registered projects at http://127.0.0.1:4780. The browser has a project selector, Lead conversation, connected Graph, status Board, categorized Inbox, agent search and live conversation detail. Arrow keys select cards; Enter opens and Esc returns. It remains read-only: send requests and answers through the terminal Lead chat.

`overseer web --demo --port 4781` runs the same interface with an isolated sample team. It makes no Codex calls and removes its temporary ledger on normal shutdown. `overseer demo` previews the terminal. Demo activity is synthetic, not running agents.

Ordinary Lead replies are matched to pending decisions in the current project. Ambiguous replies keep the draft and offer the decision selector and numbered reply commands. New work requests continue to the Lead.

Activity has a separate message editor for the selected agent. Enter sends and Shift-Enter adds a line. Agent drafts survive navigation. A reply to a waiting decision resumes its original recipient. Failed sends restore the draft.

### Automatic delivery recovery

Plans declare the files each task expects to change. Overseer queues overlapping tasks and waits for overlapping feature PRs to merge before starting their dependents. A committed implementation can publish a draft PR while checks or review are pending. The combined feature merges the current target branch, runs the configured check, and receives independent review before the PR becomes ready.

Reviewers receive matching recorded test evidence from the configured interpreter. Unavailable verification and informational notes are distinct from blocking code findings. Malformed reviewer responses and recognized transient provider failures get up to three infrastructure retries with persisted backoff. These retries preserve their original recipient and image references and do not consume the code-repair budget. After code repairs are exhausted, the Lead gets one triage turn for the current evidence. Repeated unchanged blockers escalate with their exact cause.

A detached lifecycle maintainer services retries and merge dependencies after the terminal closes. Human preference decisions and exhausted retries remain visible in Inbox.
