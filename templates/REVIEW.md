# Project Review Contracts

Read this file from the pull request's pinned base SHA.

- Preserve stable entity identity across grouping, sorting, boundaries, and downstream export or persistence paths.
- Keep missing inputs, unverified states, failed operations, and zero/empty values semantically distinct across API, UI, and exports.
- Preserve established domain rules, boundaries, precision, and authorization contracts. Escalate missing or ambiguous product policy decisions to the owner.
- Ensure repeated submissions, retries, and concurrent updates remain idempotent and properly scoped to the authorized user, workspace, and workflow version.
- Enforce read/write authorization for all protected resources and exports.
- Keep restricted assets, private keys, and runtime state out of version control and public artifacts. Inspect tests for changed state, edge cases, and cross-layer behavior. Treat skipped or missing checks separately from successful checks.
