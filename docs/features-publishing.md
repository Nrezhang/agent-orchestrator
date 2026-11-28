# Feature pull requests

A feature is the unit of delivery. Its frontend, backend, and other implementation
tasks belong to one feature; independent QA reviews supply evidence rather than
additional PRs. Each implementation task keeps its own branch and worktree. A
separate integration worktree combines the feature and produces one GitHub PR.

## Choosing the feature boundary

A main-chat request such as “Add dashboard search” goes to the Lead planner. The Lead inspects the project and defines the outcome, tasks, and skills. Once the feature and its tasks are recorded, workers can start automatically on the API and UI.
When the Lead proposes multiple independently mergeable features, the inbox shows the proposed PRs
and their acceptance criteria. Choose **Keep one feature PR** to have the Lead replan the original
request, **Approve this split** to use the displayed plan, or **Cancel this request** to stop it.
Until you answer, the proposal creates no features or worker tasks. The decision survives a restart.
Approving a proposal from `/plan` creates planned tasks for manual dispatch.

An explicit instruction such as “Build Search and Export as separate features” can start directly
when the plan matches those names. Other wording can prompt you to confirm how the work is grouped.

## Configure checks

In the Lead composer, configure a real project check once:

```text
/feature-check python3 -m unittest discover -s tests
```

The command is stored as an argument list in Overseer's state-directory
`checks.json`, keyed by project ID. This is operator configuration outside the
project checkout. The planner cannot invent a shell command and execute it as a
trusted verification action. Shell pipes, redirects, and other shell syntax are
not interpreted; use a checked-in project script for a compound check. The
feature records the configured command; an explicit feature retry loads the
current configured command.

Checks run in worker and integrated worktrees. A command that changes source
files cannot certify those changes: fix the check or stabilize generated output
and rerun it. The configured command must actually cover the feature; a zero
exit status from an irrelevant command is not evidence of useful behavior.

## Delivery lifecycle

1. The Lead records a feature, its acceptance criteria, and a frozen Git base,
   then creates its implementation tasks with real installed skills.
2. Workers with overlapping declared files are queued. Independent workers start in separate worktrees. They report a file manifest;
   Overseer commits those intended files deterministically before final checks
   and review. Unreported changes and stale evidence prevent integration.
3. After the implementation tasks pass their checks and independent review,
   Overseer merges their committed revisions into the feature worktree. It does
   not merge into your main checkout or target branch.
4. Before final verification, the latest target branch is fetched and merged into the combined feature. The configured check runs against the combined feature. An independent
   reviewer examines the combined diff and feature acceptance criteria.
5. A failed combined check, review finding, or merge conflict routes a bounded
   repair attempt to the integration worker. It uses an implementation skill;
   the independent reviewer remains read-only. Exhausted repairs become a Lead
   triage turn with evidence. Infrastructure failures have a separate three-attempt retry budget. Conflict files are retained rather than reset.
6. As soon as committed implementation is available, Overseer can push a draft PR with checks and review explicitly pending. It can contain a partial feature while other tasks run. The feature stays in building state. Current passing combined evidence permits pushing the certified revision and marking that same PR ready. Follow-ups return an existing ready PR to draft before unverified commits are pushed. The Lead displays its URL. Merging the PR remains your choice.

Publication uses Git and the authenticated `gh` CLI, not instructions asking an
agent to push. It requires one matching fetch/push origin on `github.com`, a
target branch, and GitHub authorization. It never force-pushes. The PR body uses
the feature title and validation summary rather than copying internal operator
prompts or local paths.

## Dependencies and follow-ups

A feature can name one prerequisite explicitly. Declared file overlap can add multiple automatic prerequisites. Every prerequisite must merge before the dependent feature starts. Its workers are held until
GitHub reports that prerequisite PR as merged **and** a fetched target branch
contains the reported merge commit. Overseer then freezes the dependent feature's
base at that fetched target revision. A closed but unmerged PR does not satisfy
the dependency. Plan-only requests remain planned until explicitly dispatched.

Dependency checks run in the detached lifecycle maintainer and explicit feature retries. They continue when the terminal is closed. UI snapshots remain read-only.

Follow-up implementation starts from the latest passing integration revision. An early draft without an integration review uses its clean committed integration HEAD. Fresh combined checks and review gate the final update to that same PR.
Before pushing a follow-up, Overseer checks that the branch lookup returns the
recorded PR and that it is open. A missing or different PR blocks publication.
Once GitHub confirms closure or merge, start a new feature for further work.
This also applies to repairs requested by task ID and to follow-ups already building.
Retrying a blocked feature with a confirmed closed or merged PR returns its link and preserves the failure details.
If GitHub reopens that PR, the failed follow-up becomes blocked again so retry can rerun its checks and review.
An integration repair already running when the PR closes or merges can finish. Overseer then records the terminal PR status and skips further checks and publication.

## Failure and recovery

Feature integration and publication take an exclusive local process lock.
Concurrent lifecycle callbacks cannot create duplicate integrations or PRs, and
an explicit retry cannot interrupt an active operation. OS process termination
releases the lock; retained Git worktrees and the ledger permit an explicit retry.

```text
/feature-retry FEATURE_ID
```

A retry resumes integration from the retained branch, reruns checks and review,
and looks up a PR for the exact feature branch before creating one. This also
handles a crash after a successful push or PR creation but before ledger recording.
An existing PR with a different target, a closed PR, remote branch divergence,
or invalidated evidence blocks publication instead of overwriting remote work.
If checks were not configured when workers finished, configure them and retry
the feature. Finished member tasks receive their missing or stale check/review
evidence before integration; you do not need to verify each one manually.

Publication failures are retried against the same committed revision and matching evidence with a persisted, bounded infrastructure budget. Source changes cancel stale retries. Reviewer transport failures, invalid verdict responses and unavailable verification use this same recovery mechanism independently of code repairs.

Automatic publishing requires network access and a working `gh` installation.
GitHub Enterprise hosts are not supported by this initial implementation.
Checks and reviews cover the recorded Git tree; ignored files and external state
still require meaningful integration checks.

## When agents leave the active team

While the terminal, browser dashboard, or watch command is open, Overseer checks
recorded GitHub PR URLs in the background at startup and periodically, even when
workers are idle. All processes share a two-minute lookup limit per URL and the
last confirmed state survives restarts. An unavailable PR keeps its previous state.
Reopening a closed PR brings its team back on the next successful check.

After GitHub confirms closure or merge, finished, idle, failed, or interrupted agents whose tasks
are awaiting review, verified, or blocked leave the terminal tree and browser Graph and Board. This includes member
workers, the integration worker, and their reviewers. Standalone tasks use the
PR recorded with `/link`. A comment link, trailing slash, or different capitalization of the owner or repository
all identify the same PR and share its lookup limit.
Agents stay visible while they have an active run, a check in progress, or an unanswered question.
At startup, during polling, and on retry, Overseer checks the feature lock.
An abandoned integration or publication takes its confirmed terminal PR state,
or becomes blocked for retry if the PR is open or unknown. The OS also releases
each check’s lock when its process exits, so PID reuse cannot keep a worker visible.

The integration worker also stays visible while Overseer merges changes, runs
the combined check, or publishes the PR. If the PR closes or merges during
integration and a conflict or failed check prevents completion, the feature
records the failure and the confirmed PR state.

Selecting a retired agent
returns you to its project’s Lead and preserves your draft. The ledger retains
the tasks, checks, reviews, transcripts and worktree paths, and the worktrees
stay on disk.

While the dashboard is open, Overseer also rechecks verified worktrees in the
background. If the files change after a passing review, the Board shows that
the task needs review at the next evidence check.
