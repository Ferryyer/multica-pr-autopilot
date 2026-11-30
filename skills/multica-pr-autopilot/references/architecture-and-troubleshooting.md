# Architecture, Configuration & Troubleshooting

## Configuration and Workflow Bootstrap

1. Copy example configs (never commit live `config/team-review.json` or `config/relay.json`):
   ```bash
   cp config/team-review.example.json config/team-review.json
   cp config/relay.example.json config/relay.json
   ```
2. Populate workspace UUID, agent UUIDs (`AUTOPILOT_WORKSPACE_ID`, `AUTOPILOT_DELIVERY_AGENT_ID`, `AUTOPILOT_REVIEWER_AGENT_ID`), bare mirror directory, SQLite state path, `restricted_paths`, and repository bindings.
3. Install `templates/REVIEW.md` and `templates/pr-check.yml` into each managed target repository.
4. Run `python3 workflow_contract.py --check --config config/team-review.json --project <PROJECT_UUID>` before passing `--apply`.

## Stage Contracts and Bundle Handoff

- **Stage 1 — Delivery (`instructions/delivery.md`, `tools/check_delivery_skill.py`)**:
  - Must stay `<= 6000` characters, use flat scalar frontmatter (`name: pr-delivery`, `description: ...`), scan every commit in `base..head` with `git ls-tree -r -z`, and emit a single fenced `pr-delivery` JSON receipt (`issue`, `repository`, `pr`, `base_ref`, `head_ref`, `head`, `ready`, optional `standalone`) in the final output body.
  - When source lives in an isolated member environment, `tools/prepare_handoff_bundle.py` creates a verified incremental Git bundle plus `bundle-handoff` metadata (`bundle_sha256`, `base`, `head`, `commit_count`).
- **Stage 2 — Single-PR Sandbox Review (`team_review.py`, `review_evidence.py`)**:
  - Pins `base`, `head`, and `policy` commits into a private bare mirror, runs non-mutating conflict previews (`pr_conflicts.py` using `git merge-tree --write-tree` in an alternates scratch repo), and validates `review-evidence/v1` proofs (`wrappers/review-proof.py`) alongside `pr-review` JSON receipts.
- **Stage 3 — Batch Merge Review & Approved Merge (`merge_review.py`, `approved_merge.py`)**:
  - Coalesces 1–4 passing PRs targeting the same base branch, simulates sequential virtual squash merges to catch cross-PR schema/API/config coupling, and executes CAS-verified squash merges on risk rules, owner approval, or drag-to-Done.

## Sandbox and Feishu Troubleshooting

- **`bwrap` reviewer fails immediately**: Verify `bubblewrap` is installed on the Linux host, unprivileged user namespaces (or setuid `bwrap`) are permitted, and `wrappers/services.json` (copied from `wrappers/services.example.json`) points to valid agent CLI paths outside `$HOME`.
- **`test_ws_cards.py` skipped during local test runs**: Expected when optional `lark_oapi` is not installed; install `lark-oapi` in a venv to exercise live Feishu WebSocket frame decoding tests.
- **Feishu interactive card action rejected**: `decisions.py` enforces operator `open_id`, `tenant_key`, `app_id`, `expected_revision`, and proposal hash inside the 3-second callback window. Refresh the card or check operator allowlists if CAS rejects a stale click.
