# Agent Orchestrator

**Run `overseer` in any project folder. Describe the work. Follow every agent's conversation in your terminal.**

Agent Orchestrator is a local control center for a lead and a team of Codex coding agents. It keeps projects, chats, tasks, skill assignments, branches, checks, reviews, questions and usage in one persistent ledger. The terminal UI takes its cues from Codex CLI: a conversation, a composer, visible tool activity and keyboard navigation, with a sidebar for the whole team.

```text
 Agent Orchestrator / launchpad                         2 running   1 need you
 ────────────────────────────────────────────────────────────────────────────
 Conversations                │ Lead                              idle
                              │ lead / find-skills / read-only
 launchpad                    │
   ● Lead                     │ › You
     find-skills              │ Build the workspace with keyboard navigation.
   └ ○ Design the workspace   │
       frontend-design        │ ● Lead
   └ ● Build navigation       │ I've assigned independent tasks to specialists.
       react-best-practices   │ Each has an installed skill and its own branch.
   └ ○ Review keyboard access │
       verification-before-…  │ ◇ Orchestrator
                              │ Design is ready for checks and QA review.
                              │
                              │ ────────────────────────────────────────────
                              │ › /inbox
                              │ ────────────────────────────────────────────
                              │ Enter send   /tasks   /skills   Ctrl-Q exit
```

## Install once, use from any folder

Requirements: macOS or Linux, Python 3.9+, Git, Node.js/npm for skills, and an installed, signed-in [Codex CLI](https://developers.openai.com/codex/cli/). No API key is stored by Agent Orchestrator. Codex uses its own authentication and configured model.

Clone this repository, then run its installer:

```sh
./scripts/install
```

The installer links `overseer` into `~/.local/bin`. If that directory is not already on PATH, add this to your shell configuration and open a new terminal:

```sh
export PATH="$HOME/.local/bin:$PATH"
```

Alternatively, install the Python package with `pipx install .`, or use `python3 -m agent_orchestrator` directly from this checkout. The `agent-orchestrator` package entry point is an alias for `overseer`.

```sh
cd /path/to/a/project
overseer
```

Projects must be Git repositories with at least one commit. Before dispatch, commit or stash changes: workers branch from committed HEAD. Keep installed skills committed or ignore `.agents/`, `.codex/skills/` and `skills-lock.json` in the target project's `.gitignore`.

## First project

Install the overseer's discovery skill with the requested Skills CLI workflow:

```sh
overseer skills bootstrap
# npx --yes skills add https://github.com/vercel-labs/skills \
#   --skill find-skills --agent codex --yes
```

Install the example design, frontend and QA presets:

```sh
overseer skills setup
overseer
```

Describe the project in the lead chat. The lead inspects it, creates independent tasks with explicit installed skill assignments, and dispatches up to three workers at once. Remaining tasks queue and start as workers finish. A plain message in a lead chat runs this plan-and-dispatch flow. Use `/plan REQUEST` to inspect a plan before dispatch, or `/report` for a conversational progress assessment.

Each worker gets a separate `orchestrator/t-…` branch and worktree. Closing the console leaves running agents and their task queue alive. Reopen `overseer` from any registered project to see the same global conversation sidebar.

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

Skills are loaded from project `.agents/skills` and `.codex/skills`, plus user `~/.agents/skills` and `$CODEX_HOME/skills` (default `~/.codex/skills`). Project skills win. Installation uses `npx skills`; the application does not invent missing skills. Search results need a source/quality review before installation, following `find-skills` guidance. Skill installation is an explicit operator command; the lead can report a missing skill instead of silently installing third-party content.

## Terminal controls and commands

Tab switches between chat navigation and the composer. Ctrl-N/P selects conversations; Page Up/Down scrolls; Enter sends; Ctrl-Q or `/quit` exits. The sidebar folds away on narrow terminals; Ctrl-N/P still switches chats. Minimum size: 66 × 16.

| Command | Behavior |
| --- | --- |
| `/bootstrap`, `/setup` | Install discovery or discovery plus example role skills |
| `/find QUERY`, `/install SOURCE NAME`, `/skills` | Discover, install and inspect skills |
| `/plan REQUEST` | Lead creates a plan without dispatching |
| `/run REQUEST` or a plain lead message | Plan and dispatch independent tasks |
| `/task SKILL DESCRIPTION` | Create one explicitly assigned task |
| `/tasks`, `/dispatch TASK_ID`, `/dispatch all` | Inspect or dispatch the task ledger |
| `/verify TASK_ID COMMAND [ARGS]` | Run a check in the worker's worktree and record its exit/output |
| `/review TASK_ID [QA_SKILL]` | Start a separate read-only reviewer |
| `/link TASK_ID https://…/pull/NUMBER` | Attach a PR link |
| `/inbox`, `/answer NUMBER TEXT` | Read decisions and resume an agent with your answer |
| `/report`, `/usage`, `/recover`, `/help` | Progress, usage, crash recovery and command reference |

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

A worker's “done” or “tests passed” statement always remains **needs_review**. A successful Codex turn and exit code do not certify a task. The inbox conservatively flags every worker completion for evidence review, including unsupported success prose. It is not a natural-language claim classifier.

A task becomes **verified** only when an explicit check exits zero and an independent reviewer reports a valid pass with no findings. Both records must match HEAD and a fingerprint of the current tracked diff and untracked file contents. Later edits invalidate the evidence when status is read. Checks that change source files fail certification; rerun after generated output is stable. Ignored files and external state are outside the fingerprint, so verification still depends on meaningful checks and reviewer judgment.

Workers may return `{"question":"…"}` for human decisions. Failed runs and pending reviews also enter the inbox. `/answer` resumes the corresponding conversation; it cannot override a pending verification requirement.

Workers use Codex `workspace-write`; leads and reviewers use `read-only`. Noninteractive runs use approval policy `never`, so actions that require approval fail and surface as blockers. Check commands are explicit human commands run locally in the worker worktree with a five-minute timeout; shell operators are not interpreted. Use an existing test script for complex checks. No automatic merge, push or PR creation occurs.

Review and merge worker branches yourself after verification. Branches and worktrees are retained for inspection; this version does not automatically integrate dependent tasks or clean up branches.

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

Replace those example zeros with your actual rates. Rates apply to future runs, and the ledger reports how many runs were priced. It is not a billing estimate for subscriptions or mixed models.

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
