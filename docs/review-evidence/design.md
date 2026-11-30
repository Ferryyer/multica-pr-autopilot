# Review evidence v1 — candidate protocol

This candidate is offline repository material. It does not install instructions,
change handlers, enable a controller, approve a merge or certify product delivery.

Before implementation, the agreed protocol is:

* Project `evidence_protocol` explicitly selects `review-evidence/v1` and names
  platform/account targets. Freeze that selection at the first durable claim,
  including a preparing claim. Absence means legacy forever for that claim.
  Never reinterpret a persisted claim through current configuration.
* Preserve the existing claim/context hash, exact base/head, current PR checks,
  previous findings, rework limit and human acceptance routing.
* Add `evidence` to opted-in receipts: original title/description coverage with
  exact text spans, code/context references, static review completeness, exact
  head trusted CI, named platform/account observations or gaps, and actually
  loaded skills with their hashes and selection reasons.
* Comments can support evidence but cannot replace the original title/description
  as requirement sources. Attachment names are metadata, not viewed pixels.
  The initial protocol has no attachment-content reader; unsupported attachment
  references cannot prove observations. An account/platform observation cites
  a frozen comment containing the exact head and remains a reviewer's judgment.
* `outcome=pass` is a static code verdict. `readiness=ready` only means all the
  declared structural evidence slots are filled for independent verification.
  Neither is owner acceptance, deployment or a semantic completeness proof.
  Honest gaps do not become invented code defects or prevent a static verdict.
* Validation can enforce source spans, frozen identifiers, evidence types and
  stage consistency. A reviewer can still omit a requirement within a long
  paragraph or misjudge a cited observation. Independent semantic review and
  identical-input replay are required; schema tests cannot substitute for them.

The candidate prompt consolidates the three always-loaded methods into one
resident contract. Connected-code, failure-path and test-analysis modules are
selected by the reviewer after inspecting the entire diff. Selection never
reduces diff coverage. Security/read-only rules, exact snapshots, prior findings
and receipt rules stay resident. The receipt records actual loads, not a claim
that automated routing understands every risk.

Compatibility: no database migration or default activation; unknown configured
versions fail before a new claim is written. Legacy receipts retain their
existing behavior. Malformed opted-in receipts take the existing
`awaiting_verification` path. Static passes still enter existing human acceptance.
Rollback consists of leaving this candidate disabled and using the pinned base;
once v1 claims exist, drain them with a v1-capable reader before a binary rollback.
