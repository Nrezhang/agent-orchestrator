# Feature completion and Lead interaction proposal

This document describes proposed lifecycle work, not currently available commands.

## One PR per feature

Today a user request creates independent tasks, each with a worker branch and
worktree. There is no persistent feature entity. QA reviewers inspect a worker's
worktree read-only; they do not contribute implementation branches. `/link` only
records an existing PR. Workers may leave uncommitted files, and Overseer does not
automatically publish or integrate them.

Introduce one feature record per independently requested PR, with title, acceptance
criteria, target branch, frozen base commit, integration branch/worktree, status,
and PR URL. Associate implementation tasks with that feature. Freeze the base
once, rather than reading project HEAD separately at each dispatch.

For example, “Add search and CSV export as separate PRs” should create two
named features in the same Lead conversation. “Include archived records in the
export” should update the export feature and its existing PR if already open.
If a follow-up could apply to either feature, offer both names for selection.
Queue messages that arrive while the Lead is planning. Each feature can proceed
as soon as its own tasks and integration checks allow. When one feature needs
the other's changes, record the dependency and integrate against the updated
target after the prerequisite merges.

The proposed lifecycle is:

1. Lead plans independent tasks against shared contracts and the frozen base.
2. Workers implement in separate worktrees. Keep dependent implementation in one
   task initially; do not let sibling workers write the same working directory.
3. Overseer records intended worker changes as commits before final certification.
   It must inspect unexpected/untracked files rather than blindly commit every
   artifact. Checks and reviews must match the committed state.
4. Overseer integrates the recorded worker commits into a separate feature
   worktree in a recorded order. Conflicts become scoped repair work; no automatic
   choice of one side. Record integrated commits so retries do not replay work.
5. Run feature-level checks and independent review of the combined tree. Passing
   individual tasks does not prove the frontend and backend work together.
6. Deterministic orchestrator code pushes the feature branch and opens one PR
   after its current check and review evidence pass. Record the remote head and
   PR URL, and look up an existing PR by head branch before retrying publication.
7. Report the PR and evidence in the Lead conversation. Merging into the target
   branch remains a separate user action.

Reusing task fingerprints is appropriate, but feature evidence needs its own
association. Publication must reject stale evidence, missing commits, unresolved
conflicts, and an unexpected remote head. GitHub authentication or push failures
should preserve local work and present a recoverable blocker. Tests must use
temporary repositories and a fake GitHub CLI, including partial publication and
retry scenarios.

## Natural language and decision choices

Today ordinary requests and single pending decision replies already work through
the Lead composer. Worker cards are inspection views; selecting one does not
change the composer recipient. Slash commands expose operations such as checks,
reviews, and reporting. `/report` supplies task state explicitly, while ordinary
Lead turns do not receive the same fresh ledger context.

To make routine control conversational:

- Supply current feature, task, check, review, and blocker state on every Lead turn.
- Extend validated Lead output with a small set of operations on existing IDs:
  request status, resume a worker with scoped corrections, rerun a configured
  check, or retry a review. Use engine operations rather than model-generated
  shell commands. A check needs a known project command or explicit user input.
- Store human decisions separately from verification notices and failures, with
  a question, concrete options, recommendation, and decision ID.
- Render selectable choices in the main Lead pane, with a free-text alternative.
  Bind answers to an explicitly selected decision. The current implicit routing
  of all text to the sole pending decision can mistake a status question for an
  answer; remove that ambiguity when adding the decision UI.
- Deliver concise lifecycle updates in the Lead conversation. Keep slash commands
  as shortcuts, not the only way to discover or perform an operation.

QA failures should route repair work to the original implementation worker.
Replying to a reviewer inbox item is not an implementation repair workflow.
Automatic repairs need bounded attempts and must preserve failed-review evidence.

## Workspace and skill boundaries

Each implementation task has a full isolated working copy on its own branch;
Git object storage/history are shared. Sibling changes are invisible until
integrated. The proposed feature worktree is an additional integration copy.

Automatically installed skills live in Overseer's local state directory under
`skills/<project-path-hash>/`, outside the source checkout. Their instructions are
passed to agents without adding third-party bundles to feature changes. Manual
`/install` and `/setup` currently install in the project directory.

Ponytail is optional coding guidance about scope, reuse, simplicity and checks,
not a model or runtime. It is not an Overseer default dependency or skill.
