# AGENTS.md

## Overview

`multica-pr-autopilot` is a deterministic Python 3.11+ PR delivery, `bubblewrap` (`bwrap`) read-only AI code review, `git merge-tree` conflict preview, 1–4 PR batch merge-review, and Feishu interactive card CAS decision-bridge engine for Multica, bundled with an Agent Skill (`skills/multica-pr-autopilot/SKILL.md`).

Read `REVIEW.md` before modifying controller state machines, sandbox wrappers, receipt validators, or merge gates.

## Verification Commands

- **Validate delivery skill contract**: `python3 tools/check_delivery_skill.py`
- **Run controller unit tests**: `python3 -m unittest discover -s tests -p 'test_*.py' -v`
- **Run demo tests**: `python3 -m unittest discover -s demo -v`
- **Diff & whitespace hygiene**: `git diff --check`
- **Validate Agent Skill discovery**: `npx skills add . --list`

## Hard Invariants (Never Violate)

- **Reviewer sandbox & read-only boundary**: Reviewers must never execute candidate PR code/hooks (`core.hooksPath=/dev/null`, `core.fsmonitor=false`) or mutate repositories, issues, or credentials; preserve `bwrap` `$HOME`/`/tmp` masking and ambient token scrubbing.
- **SHA-256 context & policy pinning**: Always verify `context_sha256`, `policy_sha256`, and `review-evidence/v1` scope hashes before accepting verdicts; preserve frozen evidence fixtures in `docs/review-evidence/` and `instructions/review-evidence/skills/`.
- **Durable SQLite intent & CAS**: Commit outbound decision intents before mutating Multica/GitHub and mark interrupted mutations `uncertain` rather than auto-replaying.
- **Data & secret hygiene**: Never commit live `config/*.json` (beyond `*.example.json`, `flow-contract.json`, `rules.json`), SQLite databases, `.env`, Feishu/Multica tokens, real workspace/user IDs, or `restricted_paths` assets.
