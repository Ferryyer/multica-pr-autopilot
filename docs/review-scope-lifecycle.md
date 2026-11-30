# Original-source lifecycle (TASK-32)

This candidate fixes controller lifecycle behavior on baseline
`ee021fb88e9e8b3980df114535ea6aef7e1799fc`. It does not activate the
candidate or establish the outcome of TASK-21's independent prompt quality A/B.
The fixed reviewer prompt, its three skill modules, `review-evidence/v1` version,
and reviewer/developer receipt fields are unchanged.

The scope is the exact UTF-8 title and description hashes (not a semantic
similarity judgment). Revision is retained as provenance. A state/comment-only
revision change may resume preparing the same claim, preserving its original
protocol, targets and skill hashes. An actual source change invalidates the old
review for the current issue even when PR, base and head are identical.

## Durable history and retries

`team_review` is migrated transactionally from either earlier tuple-key schema
to append-only claim identity. Existing claim JSON, run IDs, results and order are
preserved, including byte-identical legacy handoff notes. Updates address the
claim UUID, so a later scope cannot overwrite an earlier same-head claim.
Insertion/deduplication is serialized; preparation-to-intent uses a state CAS.
Context filenames include their content digest so overlapping attempts cannot
overwrite the winner's frozen context.

A different source during preparation marks that preparation stale without
sending a run. A subsequent scan can claim the new source. An already dispatched
run drains first; its validated receipt, findings, owner outcomes and rework count
are retained. A changed source enters `scope_stale` before a CAS return to delivery
with `suppress_run=true`, then becomes `stale`. This durable transition recovers
from revision conflicts and lost responses on restart. It checks that the latest
run still belongs to this claim; a newer unrelated run leaves it uncertain instead
of being overwritten. Another developer receipt/scan can claim the new source on
the same PR/head once. Returning A -> B -> A cannot redispatch A for that tuple.
No wakeup, additional scheduler, or automatic developer run is introduced.

Only explicit 409/412 dispatch rejections return intent to preparing. An unknown
dispatch outcome remains intent/uncertain until its exact handoff/run can be
reconciled. Result writes re-read the source after GitHub I/O and use issue revision
CAS. A result_intent retry checks source before accepting an already reached target
or retrying a write. `scope_stale` recovery also participates in the existing
missing-handoff guard. Existing non-retryable write errors, owner stops, exact Git
SHA checks, workflow bindings and the rework limit remain enforced. The rework
limit now closes a review cycle with a controller-only `handback` outcome that
returns the issue to its last delivery pusher; a delivery run created after the
handback opens a fresh two-round cycle (see docs/ops/02, item 5).

## Legacy and merge consumers

V1 uses its existing frozen contract sources. New v0 claims freeze internal
`issue_sources`; this adds no reviewer receipt requirement. Pre-upgrade v0 claims
with a context use its checksum-verified original issue snapshot without changing
their handoff bytes. Old v0 preparations without any snapshot may finish preparing
and bind their first context, still using v0. This exception is explicit at
preparation call sites; missing sources never match by default. A missing/corrupt
historical context cannot be used as merge authority.

For historical completed v0 records without a binding, or with a context file
that no longer exists, coverage is unknown. Such a record is not a cache hit.
A legal developer receipt can enter the existing preparation path on the same
PR/base/head, freezing the current source in a new claim. That new claim then
supplies the normal source deduplication, including across restart or a temporary
mirror failure. The historical claim/result/finding is preserved; old blockers
still require a positive resolution. An owner result still stops recovery, and
intent/running/uncertain/result_intent states still protect pending writes. A
missing snapshot is not retroactively filled with current issue text. Corrupt or
unreadable snapshots other than a missing file still fail closed for investigation.

ApprovedMerge requires the latest completed pass to match the current source,
rechecks it before sending merge, and preserves all existing owner approval,
acceptance-event, target, exact-head and CI checks. Lost merge responses are only
read back; a changed source or newer review prevents closing the current issue as
done. Pre-upgrade sent intents can recover a missing internal source field from
the same verified review/context, but are never re-sent or rebound to live text.
A historical complete claim with neither hashes nor a verifiable context is not
positive merge authority.

## Validation and operational boundary

`tests/test_review_lifecycle.py` drives the real consider/tick/reconcile and
ApprovedMerge state machines with the existing fake Native/GitHub services. It
covers preparing/running/result_intent, same-head deduplication, findings, owner
stops, legacy/schema migration, overlapping preparation, concurrent CAS edits,
unknown writes and restart recovery. New regression tests are injected unchanged
into the baseline checkout to show behavioral failures; no candidate helper is
imported by that checkout. Full discover and demo logs, exact commit IDs and test
file hashes are delivered with the work item. No real API, live SQLite, real owner
approval or production deployment is exercised by these fixtures. SDK tests may
skip under plain Python; logs explicitly report this.

Issue CAS closes the Native read/write race. GitHub merge and Native issue edits
are independent services: edits strictly after the last source check cannot be
made atomic with GitHub's merge API. A late edit cannot produce a done closure for
the changed issue, but cannot undo a GitHub merge already sent under valid owner
approval. Changing that guarantee requires a cross-service approval/locking
protocol, outside this lifecycle correction.

No live controller configuration or database is changed by this delivery. For
local rollback, use the baseline checkout and a separate fresh fixture database.
Before any future activation, preserve a database backup and exact controller
version. Do not run the old tuple-addressed controller against a migrated database
that now contains multiple same-head claims: its broad updates are incompatible.
A production downgrade must restore the matching pre-upgrade snapshot after
accounting for external writes, with operations/owner authorization. This task
authorizes neither that activation nor a production rollback.
