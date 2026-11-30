# Receipt schema and limitations

Opt in per project with (the shipped example remains disabled):

```json
{"evidence_protocol":{"version":"review-evidence/v1","targets":[
  {"kind":"platform","name":"macOS native client"},
  {"kind":"account","name":"owner Feishu account"}]}}
```

Configured targets may include optional `"paths": ["dir/", "file.py"]` (`/`-suffixed directory prefixes or exact paths); unmatched targets are omitted when freezing a new claim, and a missing or mismatched PR file list fails closed by keeping all targets.

The claim freezes version, original source hashes/revision, targets and candidate
module hashes at its first INSERT, before materialization. Retries do not read
new configuration. Context creation verifies the frozen original source. A task
revision change during preparation requires human reconciliation; it cannot
silently redefine an existing protocol. New versions require new implementation.

Legacy top-level receipt fields are unchanged. New claims additionally require:

```json
{"evidence": {
  "version":"review-evidence/v1", "context_sha256":"<claim hash>",
  "requirements":[{"id":"R1", "origin":{"source":"title","start":0,"end":3,"quote":"..."},
    "status":"covered", "reason":"review judgment", "references":[
      {"kind":"code","head":"<exact head>","path":"client.py","line":1}]}],
  "static":{"status":"complete","reason":"entire diff, callers and tests inspected"},
  "tests":{"status":"verified","head":"<exact head>","check_ids":[1],"reason":"trusted CI"},
  "targets":[{"kind":"platform","name":"macOS native client","status":"unverified",
    "reason":"no native observation","references":[]}],
  "skills":[{"name":"test-analysis","sha256":"<frozen module hash>","reason":"CI changed"}],
  "readiness":"gaps"
}}
```

The abbreviated example omits the required description and account entries.
Offsets count Unicode characters, not bytes. Original sources are `title` and
`description` only; each nonempty field needs an origin, not just a context reference.
Deduplicate within a field. For equivalent title/description behavior, use two
IDs/origins: the second reason says "Same behavior as <ID>; source alias only"
and copies status/references. This preserves provenance, not a second outcome.
Additional behaviors need separate judgments; structure cannot ensure semantic
completeness. Status is covered, partial, missing or unverified; covered needs a
code citation, not proof its line exists or satisfies the requirement.

A `context` reference adds head and an exact source span from title/description
or `comment:<id>`. An `observation` reference adds head and an exact span from a
frozen comment that contains the exact head. Verified platform/account targets
need observations; these are cited reports, not controller-certified execution.
The reviewer must judge their relevance, provenance and business adequacy.
Attachment references are unsupported: filenames cannot be converted into pixels.

Verified tests require the whole frozen trusted check set, successful on the
exact head and verified CI status. Otherwise use unverified with no check IDs.
This checks check identity, not test adequacy or equivalence to native acceptance.
Every frozen platform/account target must appear exactly once, with verified or
unverified status and a reason; missing scope cannot masquerade as success.

`skills` lists actual candidate module names, hashes and reasons; it may be empty.
Hashes pin the reported version, not proof a model actually read it. The resident
contract is always present and not a loaded skill. Check its module manifest in
the claim before loading from the trusted deployed package. Routing is reviewer
judgment and cannot discard changed files. `readiness=ready` requires static pass,
covered declared requirements, verified tests and all targets verified. `gaps` is
allowed even when some/all stages succeeded. This field never changes pass_status,
merge authority or acceptance: static pass with gaps still goes to existing human
acceptance. Do not enable automated completion on this field.

The validator checks structure, exact source citations and stage consistency. It
cannot detect plausible but irrelevant code citations, false observation prose,
missed requirements within a field or unreported skill use. Same-input independent
quality replay is mandatory and remains unexecuted for this candidate.
