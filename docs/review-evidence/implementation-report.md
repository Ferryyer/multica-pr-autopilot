# TASK-21 candidate implementation handoff

Base: `6e8be13713f8cf2acdcd5d54e2625ed9fb1b8380` (TASK-20).
Candidate head is recorded after commit in the issue comment and SHA-bound test
artifact; no self-referential head is embedded in the source commit.

Changes: `team_review.py` adds only new-claim opt-in freezing, context source
validation and the receipt validator call. `review_evidence.py` handles the new
structural contract. Existing exact base/head, previous blocker handling, rework
limit, live PR check and human acceptance routing are preserved. No default config
or online instruction/skill/controller/workflow is changed. The candidate only
has its original bundle remote; this delivery is a local commit, without a push,
merge, PR or deployment claim.

The candidate prompt merges repeated pinned-review, receipt and read-only rules
from the frozen main prompt and three mandatory skills into the resident contract.
Three small modules retain connected-code, failure-path and behavioral-test
methods. Their selection is manual reviewer judgment with usage hashes/reasons,
never an automated claim of complete risk detection. All diff coverage, trust
boundaries, exact SHA and old findings remain resident. Metrics include the schema
text; read `prompt-metrics.json` for exact byte counts/hashes and counting scope.

Actual implementation skill used this run: `handle-issue`, for local diagnosis,
change isolation and relevant validation. Its upstream no-commit/no-reply ending
is overridden only by this task's explicit authorization to commit locally and
handoff in Multica. The five frozen baseline skills were read as comparison data;
they were not invoked as independent review or used to self-approve this change.
No reviewer/verifier identity or model configuration has been changed.

Validation: 31 new integrated tests exercise claim creation, persisted retries,
context pinning, receipt parsing, state transitions, legacy compatibility, old
blocker retention/resolution and the exact-head stale-result gate. Sixteen
negative cases run against the exact base produce behavioral assertion failures
because old code accepts their malformed evidence and advances to human acceptance;
the candidate rejects them into awaiting_verification. The runner asserts zero
import/runtime errors on the base. Full discovery includes all controller tests.
Exact final counts, commands, interpreter, commit and logs are in delivery artifacts.

Boundaries: the validator cannot prove that every requirement inside a field was
identified, a code reference is relevant/existent, prose observations are true,
tests suffice for native acceptance, or a reported skill was really read. One
regression deliberately demonstrates irrelevant code citations passing structural
validation. Platform/account evidence is a cited reviewer judgment; the controller
does not create or certify those observations. Preparing claims whose issue
revision changes are held for reconciliation instead of silently recaptured.

Pending: independent old/new identical-input quality/latency evaluation described
in `replay.md`, real native/owner-account acceptance, independent review and delivery
verification. The full-evidence positive control is synthetic. Do not treat it as
real external acceptance or close TASK-21 from schema tests. No new owner decision
is requested at this implementation step.

Rollback: leave candidate disabled to retain the base behavior. If later activated,
drain v1 claims with a v1-capable reader before reverting the binary; disabling the
project option only affects new claims. Revert this isolated local commit to remove
the candidate; never rewrite the read-only baseline or change existing claim meaning.
