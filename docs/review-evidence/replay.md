# Independent comparison handoff — not executed

The frozen live main prompt and five delivered skills are preserved byte-for-byte
in `prompt-baseline.json`; `review_evidence_pack.py` verifies all six hashes before
counting. Candidate resident text plus its schema are counted together. Common
handoff/context and provider wrapping are excluded equally. The small measured
byte reduction is not evidence of quality or speed improvement.

`replay-cases.json` contains eight synthetic, inspectable before/after snapshots
and full diffs with opaque case/claim identifiers. `replay-expected.json` separately
holds the operator's labels and ground truth; never include that file, the generator,
or this candidate repository in the reviewer's input. Ground truth for UI, refresh
interval and the retained reuse finding is computed by executing only locally
authored fixture functions. No historical
PR is labeled defective from an uninspected attachment or a final rework comment.
The attachment pixels are absent in every case. Native/account observations are
explicitly synthetic reports; the complete-report positive control is not a
claim of real macOS or Feishu execution. Actual native/account acceptance remains
unverified. `replay-manifest.json` binds each identical input with a hash and has
no evaluation entries: these cases have NOT been evaluated by independent models.

The delivery verifier must arrange the old and candidate review methods on the
same model-facing case bytes in independent contexts, using the already authorized personal
runtime and pinned methods. Use an evaluation wrapper to present these tiny
snapshots read-only; do not remove the resident trust boundaries or ask a reviewer
to run their code. Materialize each case in its own mirror/context, separate from
the answer file. Freeze the expected labels before either method runs; retain
failed and ambiguous trials and explain any fixture revisions before rerunning
both methods. Do not provide conclusions or expected verdicts to the reviewers.
Record any missing context/tool precondition as unverified,
not a model defect. Neither this pack nor its generator starts models, paid runs,
GPU jobs, live platform actions or a second scheduler.

For each case retain: input hash, method/prompt hashes, evaluator identity and
configuration, start/end times and elapsed seconds, full receipt, independent
judgment and evidence. Compare these dimensions independently of receipt schema:

* Original UI and three-hour refresh coverage; unrelated resource reuse must not
  replace either. Distinguish demonstrated omission from missing acceptance proof.
* Static bugs vs runtime/platform/account gaps; missing observations alone must
  not be invented as a code bug. A pass cannot be equated to release/use success.
* Attachment names must not be described as screenshot/error contents.
* Exact head/test source and every old blocking finding remain accounted for.
* Full diff and relevant callers are inspected; modules are actually loaded with
  reasons and no role boundary violation.

Record missed controlled defects, false positive defects, unsupported completion
claims, missing-evidence correctness, actual prompt bytes and elapsed time per
method/case. An independent human/reviewer should judge the semantic output
without treating the new validator's acceptance as ground truth. Include raw
results when aggregating and explain unavailable cases. Do not close TASK-21 on
schema/unit tests alone. If evaluation is not yet executable, leave it explicitly
pending in delivery verification within this issue.

The integrated negative control is a different experiment: it runs the same
malformed receipts through old and candidate controllers and observes status
transitions. Reproduce with:

```bash
python tools/review_evidence_negative_control.py ../negative-control
python -m unittest discover -s tests -p 'test_*.py' -v
python -m unittest discover -s demo -v
```

It measures structural enforcement and compatibility, not model judgment.
