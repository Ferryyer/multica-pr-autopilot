# Owner-approved merge and delivery completion

For an opted-in evidence claim, a static `pass` can still contain unmet
requirements or missing platform, account or CI evidence. The owner's `同意`
authorizes the reviewed merge; it does not fill those evidence slots.

The merge consumer now freezes `delivery_ready` from the persisted receipt.
Before an opted-in merge, it disables that issue's native PR auto-completion
without starting another agent, then verifies the flag on the next poll. Approval,
source and PR checks are repeated after this update. An unavailable read or failed
update cannot grant merge authority. This prevents a linked-PR event from closing
the issue independently of the evidence gate; legacy claims keep their settings.
After GitHub confirms the merge, a receipt with gaps leaves the issue in its
existing owner acceptance stage and records `merged_pending_verification` with
the merge SHA. Repeated polling and restart do not repeat the merge or mark
the issue Done. The receipt remains the list of work/evidence still needed.

The owner can finish the required verification and explicitly close the issue,
or return outstanding implementation work through the existing workflow. This
change does not manufacture observations, auto-approve them, or introduce a
second background verifier. Pending-verification ledger entries are terminal
for this merge consumer; later manual issue closure is recorded by the issue
timeline, not converted into a new controller verification claim.

Legacy claims retain their prior completion semantics. Opted-in claims with
`readiness=ready` still require the existing owner approval, source/snapshot
bindings and merge confirmation before automatic completion. A missing evidence
object on an opted-in stored result cannot silently become legacy behavior.
Pre-upgrade sent intents recover new fields only from the same stored review,
including after a lost merge response; all other identity fields must match.

The consumer tests start with persisted review rows, as the existing merge tests
do. They verify real merge/status side effects and durable restart behavior;
they do not claim to validate receipt structure or the truth of observations.
Those remain covered by the evidence validator and independent acceptance.
