# Delivering features through the Lead

Configure the project check and open Overseer in the Git checkout on the intended target branch. For example, ask “Build search and CSV export as separate PRs.” The Lead records two named features. Frontend and backend workers for search contribute to the same search PR. Each feature has its own base commit, acceptance criteria, integration worktree and independent review.

“Include archived records in the export” can add work to the export feature. The Lead receives current project state and can ask you to choose the feature when the request is ambiguous. Queued messages survive closing the console. Ask “retry the failed export check” or “show me the search PR” in the same conversation. The engine validates the selected feature and task against the project before taking action.

- [Configure checks, publish one PR per feature, and recover from a failed integration](features-publishing.md)
- [Queue messages, reply to decisions, and clear or reset the Lead conversation](lead-chat.md)
