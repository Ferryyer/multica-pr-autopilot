# multica-pr-autopilot

[![skills.sh](https://skills.sh/b/Ferryyer/multica-pr-autopilot?style=flat-square)](https://skills.sh/Ferryyer/multica-pr-autopilot)

A deterministic, evidence-gated PR delivery, read-only AI code review, batch merge-review, and Feishu decision-bridge engine built for [Multica](https://github.com/multica-ai/multica).

> **中文简介**：面向 [Multica](https://github.com/multica-ai/multica) 的确定性 PR 交付、只读沙箱 AI 代码审查、批量合流预演与飞书交互卡片审批引擎——通过 SHA-256 上下文与规则锚定、`bubblewrap`（`bwrap`）只读 MCP 审查沙箱、SQLite 事务意图落盘、最多 2 轮返工自动回交（`review-handback`）以及 `git merge-tree` 无损冲突预演，实现可验证的多智能体研发闭环。

Instead of trusting prompts or letting review bots mutate repositories and credentials, `multica-pr-autopilot` enforces **cryptographic SHA-256 context pinning**, **bubblewrap (`bwrap`) read-only reviewer sandboxes**, **SQLite transactional intent before outbound writes**, **bounded 2-round rework with automatic handback**, and **human-in-the-loop drag-to-merge / Feishu card approval**.

## Try the conflict preview offline · 离线验证合并预览

From a checkout with Python 3.11+ and Git 2.38+, run the synthetic Git scenarios. They use temporary repositories and require no account or running controller.

```bash
python3 -m unittest discover -s tests -p 'test_pr_conflicts.py' -v
```

When one PR renames `old name.txt` and another edits it, both previews report `"overlap_paths": ["old name.txt"]`. Git can merge this example cleanly. Two competing edits to the same line produce a conflict in the other scenario.

在仓库根目录执行上面的命令即可复现。单个和批量预览都统计重命名前后的路径。示例中一方改名、另一方编辑，双方涉及同一文件，Git 仍能自动合并。另一组示例演示同一行的改动发生冲突。测试只在临时仓库中运行，无需账户或服务。

## Install Companion Agent Skill (Claude Code / Codex / Cursor / Antigravity)

```bash
npx skills add Ferryyer/multica-pr-autopilot
```

---

## Architecture

```mermaid
flowchart LR
    subgraph Ingress["Ingress & Human Decisions"]
        F["Feishu WS Ingress<br/>(feishu_tasks.py)"] --> R["Durable Relay<br/>(relay.py)"]
        D["Feishu Interactive Card<br/>(decisions.py)"] --> R
    end

    subgraph Delivery["Stage 1: Delivery & Hygiene"]
        H["Member Handoff / Bundle<br/>(prepare_handoff_bundle.py)"] --> DEV["Delivery Bot<br/>(instructions/delivery.md)"]
        DEV -->|"pr-delivery receipt"| TR["TeamReview Controller<br/>(team_review.py)"]
        TR -->|"Conflict Preview"| PC["PR Conflict Preview<br/>(pr_conflicts.py)"]
        TR -->|"Local Diff & Key Gate"| BL["Local Baseline Check"]
    end

    subgraph Review["Stage 2: Read-Only Sandbox Review"]
        TR -->|"Freeze Mirror Refs + SHA-256"| BW["bwrap Sandbox<br/>(public-bot-runtime.py)"]
        BW -->|"stdio MCP"| MCP["review-read-tools.py<br/>+ review-proof.py"]
        MCP -->|"pr-review receipt"| TR
        TR -->|"Rework <= 2 rounds"| DEV
        TR -->|"Rework > 2 rounds"| HB["Handback to Last Pusher<br/>(review-handback)"]
    end

    subgraph Merge["Stage 3: Merge Review & Approved Merge"]
        TR -->|"pass"| MR["Batch Merge Review (1-4 PRs)<br/>(merge_review.py)"]
        MR -->|"merge-review receipt"| AM["Approved Merge / Drag-to-Done<br/>(approved_merge.py)"]
        AM -->|"Conflict / Failed CI"| DEV
        AM -->|"Squash Merge + CAS"| DONE["Done (Verified)"]
    end
```

---

## Core Capabilities

### 1. PR Conflict Preview (`pr_conflicts.py`)
- Computes `git merge-tree --write-tree` previews in an isolated bare scratch repo with `alternates` pointing to the local bare mirror (never mutating shared refs).
- Previews both direct conflicts against the target branch and pairwise/additional conflicts caused by earlier open PRs targeting the same base branch.

### 2. Bounded 2-Round Review + Automatic Handback (`team_review.py`, `review_evidence.py`, `review_notices.py`)
- **CI evidence** — For GitHub Actions, the check and its workflow run must identify the same PR. Review verifies the base, head, trusted workflow file and job attempt. Jobs from one workflow must share a run. If the latest matching check belongs to a different PR or a partial rerun left older jobs, run the full workflow for the intended PR. Merge checks require the recorded successes to remain available alongside green current checks.
- 团队审查会核对 GitHub Actions 的 PR 关联、目标版本、工作流文件和任务轮次。若同一提交的最新同名检查属于其他 PR，或部分重跑沿用了旧任务，请对目标 PR 完整重跑。合并时还要能查到原审查记录中的成功任务。
- For commit checks, each page must report the same total. Missing rows, duplicate IDs or malformed pages pause review and merge. The notice service waits for a complete response before attributing a CI problem to a delivery. A consistent result still reflects the time of the read, and a later rerun can change it.
- 提交检查的各页总数必须一致。缺行、编号重复或分页结构异常时暂停派审与合并。通知服务会等待完整数据，避免把读取异常报告为交付的 CI 问题。重新运行检查后，结果仍可能改变。
- **Single-PR Claiming & Context Pinning**: Fetches PR `base`, `head`, and `policy` commits into a private bare mirror (`refs/autopilot-review/<claim>/{base,head,policy}`), hashes `REVIEW.md` and the frozen review context JSON, and verifies GitHub branch/PR alignment.
- **Local Baseline Check**: Fast bare-repo preflight checking whitespace/conflict markers, oversized blobs/LFS pointers (> 10 MiB), private key headers, and configurable `restricted_paths` without burning cloud CI queries.
- **Bounded Rework Loop**: Tracks prior blocking findings by stable ID across cycles. After **2** locally-fixable rework rounds (`REWORK_LIMIT = 2`), any remaining blockers trigger an automatic `review-handback` to the last human/agent pusher instead of looping infinitely.
- **Quiet Delivery Notices**: Optional, deduplicated `review_notices.py` hints (using `<!-- review-notice:<sha256> -->` markers) when a delivery run finishes without a valid `pr-delivery` receipt, with configurable grace periods and agent-mention suppression.

### 3. Batch Merge Review & Drag-to-Merge with Auto-Rebase Recovery (`merge_review.py`, `approved_merge.py`)
- **Joint Batch Merge Review**: Coalesces 1–4 approved PRs (`batch_size`, `batch_window_seconds`), precomputes pairwise and sequential virtual squash `git merge-tree` results, and dispatches one read-only batch review to catch cross-PR semantic/schema/route coupling.
- **Approved Merge & Drag-to-Done**: Supports risk-based auto-merge, owner comment approval, and drag-to-Done approval (`approved_merge.py`).
- **Auto Conflict/CI Recovery**: If a human drags a ticket to Done and GitHub rejects the squash merge (moved base conflict, dirty mergeability, or failed checks), the controller automatically bounces the ticket back to the delivery stage with a diagnostic `handoff_note` so the delivery bot rebases and updates the PR.

### 4. Feishu WebSocket Card Decision Bridge (`decisions.py`, `feishu_tasks.py`, `deploy/feishu-direct-personal-decisions.patch`)
- **Single-Consumer WS Bridge**: Piggybacks on an existing Feishu SDK WebSocket connection without spawning duplicate consumers.
- **Durable Intent & CAS**: Commits card actions (`approve`, `reject`, `defer`) to SQLite inside the 3-second callback window, validates operator `open_id`, `tenant_key`, `app_id`, `expected_revision`, and proposal hash before mutating Multica issues, and marks interrupted writes as `uncertain` instead of blindly replaying.

### 5. Bubblewrap (`bwrap`) Read-Only Reviewer Sandbox (`wrappers/`)
- Masks `$HOME` and `/tmp` with `--tmpfs`, unshares IPC/UTS namespaces, scrubs ambient `MULTICA_TOKEN` and `LD_*` variables, and blocks arbitrary shell/edit execution (`reviewer-codex.sh`, `reviewer-agy.sh`, `reviewer-claude.py`).
- Exposes read-only bare mirror access solely through the `autopilot_review` stdio MCP server (`wrappers/review-read-tools.py`) and cryptographic proof verifier (`wrappers/review-proof.py`), with `core.hooksPath=/dev/null`, `core.fsmonitor=false`, `--no-ext-diff`, and `--no-textconv`.

---

## Repository Structure

| Path | Purpose |
| --- | --- |
| `relay.py` | Core durable SQLite event relay, Multica CLI/API wrapper, and job state machine |
| `team_review.py` | Stage-1 PR review dispatcher, mirror materializer, baseline gate, and 2-round handback controller |
| `merge_review.py` | Joint 1–4 PR batch merge-review lane with sequential `merge-tree` simulation |
| `approved_merge.py` | Risk-based auto-merge, owner drag-to-Done, and failed-merge recovery |
| `pr_conflicts.py` | Non-mutating `git merge-tree` conflict preview against base and older open PRs |
| `review_evidence.py` | `review-evidence/v1` structural contract validator & scope-hash tamper guard |
| `review_notices.py` | Deduplicated delivery/CI diagnostic notice publisher |
| `decisions.py` | Feishu interactive card approval bridge with revision CAS |
| `feishu_tasks.py` | Authenticated owner DM task ingress, status queries, and response outbox |
| `ci_control.py` | Standalone CI/merge controller for isolated acceptance workflows |
| `workflow_contract.py` | Read-only Multica workflow drift auditor & snapshotted `--apply` updater |
| `flow_contract.py` | Machine-checkable 54-node specification generator (`config/flow-contract.json`) |
| `manage.py` | Workspace bootstrapper for personal Multica agents, workflows, and autopilots |
| `source_skills.py` | Commit-pinned skill manifest & verification helper |
| `wrappers/` | `bwrap` runtime wrappers, `autopilot_review` stdio MCP server, `review-proof.py`, and cutover preflight |
| `templates/` | Reusable `REVIEW.md`, GitHub Actions `pr-check.yml`, and `workflow-spec.json` |
| `tools/` | `check_delivery_skill.py`, `prepare_handoff_bundle.py`, and evidence replay utilities |
| `instructions/` | Role & skill prompt contracts (`delivery.md`, `pr-reviewer.md`, `merge-reviewer.md`, `member-handoff.md`, `review-evidence/`) |
| `config/` | Example configurations (`team-review.example.json`, `relay.example.json`, `rules.json`, `flow-contract.json`) |
| `deploy/` | Patch for integrating personal decisions & task ingress into a Feishu WS service |

---

## Quickstart

### Prerequisites
- Python 3.11+
- Git 2.38+ (for `git merge-tree --write-tree`)
- Multica CLI (`MULTICA_CLI_PATH`) and GitHub CLI (`gh`) authenticated on the controller host
- Linux with `bubblewrap` (`bwrap`) for the production reviewer sandbox wrappers

### 1. Copy & Customize Configuration

```bash
cp config/team-review.example.json config/team-review.json
cp config/relay.example.json config/relay.json
```

Edit `config/team-review.json` with your Multica profile, workspace UUID, agent UUIDs, private SQLite path, mirror root, `restricted_paths`, and repository bindings.

Set environment variables for the runtime CLI and wrapper identities as needed:

```bash
export MULTICA_CLI_PATH=/usr/local/bin/multica
export AUTOPILOT_WORKSPACE_ID=your-workspace-uuid
export AUTOPILOT_DELIVERY_AGENT_ID=your-delivery-agent-uuid
export AUTOPILOT_REVIEWER_AGENT_ID=your-reviewer-agent-uuid
```

### 2. Install Repository Templates

Copy `templates/REVIEW.md` to your target repository's main branch (`REVIEW.md`) and `templates/pr-check.yml` to `.github/workflows/pr-check.yml`. You can customize blocked asset directories via the `RESTRICTED_PATHS` environment variable (defaults to `restricted-assets,restricted_assets`).

### 3. Audit Your Multica Workflow Contract

```bash
python3 workflow_contract.py --check \
  --config config/team-review.json \
  --project <PROJECT_UUID>
```

### 4. Validate Delivery Skill & Prepare Handoffs

```bash
# Validate instructions/delivery.md frontmatter, schema table, and 6,000-char budget
python3 tools/check_delivery_skill.py

# Prepare a sanitized incremental Git bundle for air-gapped / private-tree handoffs
python3 tools/prepare_handoff_bundle.py \
  --repo /path/to/clean-repo \
  --issue TASK-123 \
  --target-branch main \
  --output-bundle ./handoff.bundle \
  --output-comment ./handoff.md \
  --test-summary "Unit tests passed"
```

### 5. Run the Test Suite

```bash
python3 -m unittest discover -s tests -p 'test_*.py' -v
python3 -m unittest discover -s demo -v
```

The four SDK frame tests in `tests/test_ws_cards.py` use synthetic callbacks on isolated
event loops and skip when `lark_oapi` is absent. They never start a live consumer.
To check for unclosed database handles locally, run the controller tests with Python 3.13+
and `-W always::ResourceWarning`.

For integrations using the internal SQLite helpers, replace direct calls such as
`worker.db().execute(...)` with a scoped transaction. Use `with worker.db() as db` or
`with bridge.connect() as db`. Fetch any rows you need inside the block. The transaction
commits on success or rolls back on error, then the connection closes. Cross-database
checks use read-only file URIs, including for paths containing spaces, `#`, `?` or `%`.

SDK 测试只处理模拟回调，不启动真实连接。调用内部 SQLite 接口时，请在 `with` 块内完成查询并取回结果。
正常退出会提交，异常退出会回滚，随后关闭连接。跨库只读检查会对路径中的特殊字符转义。

### Standalone acceptance CI

For the isolated `config/relay.example.json` flow, `ci_control.py` checks the PR number, head and pinned `main` commit on the pull request workflow. A draft needs a successful `quick` job. After review, all `required_jobs` must have unique names and complete successfully in the same fresh run and attempt. If a partial rerun carries over older jobs, rerun **all jobs** before resuming. Missing or ambiguous PR associations stop delivery for inspection.

Each poll reads up to ten pages of 100 [workflow runs](https://docs.github.com/en/rest/actions/workflow-runs) and ten pages of 100 [jobs](https://docs.github.com/en/rest/actions/workflow-jobs). Each multi-page list adds one read of its first page to check for changes in order, attempt or status. Inconsistent counts, overlapping IDs, incomplete pages and more than 1,000 results per list stop delivery. GitHub can update a run after a read, even during pagination.

The relay checks again before sending a merge and records the run and attempt in SQLite. After a lost response, it reads the PR and stops at `uncertain` if the merge is unconfirmed. Keep GitHub branch protections in place for changes between the final read and the merge.

独立验收流程会核对 PR、提交和目标分支版本。草稿只要求快速检查，审查通过后，所有必需任务须在同一次完整运行中成功。若部分重跑混入旧任务，请重新运行全部任务再恢复。关联不明、同名任务或结果页不完整时需人工核实。合并回执丢失时只回读 PR，不重发合并请求。

每次轮询分别读取最多 10 页工作流运行和 10 页任务，每页 100 条。列表超过一页时会额外回读一次首页，核对顺序、轮次与状态。单个列表超过 1,000 条、总数变化、记录 ID 重复或页面缺失时会停止交付。远端结果在翻页后仍可能变化，合并前会再次核对。

#### Finding the acceptance PR / 定位验收 PR

Development records the acceptance branch together with its candidate and main commits. The
controller checks open and closed PRs for the job marker, 100 per page, up to 1,000 entries.
A full final page needs an extra probe. Multi-page reads recheck the first page. Duplicate
numbers, a changed first page, conflicting markers, or a missing previously recorded PR stop
the operation. For larger histories, reconcile the PR manually. A remote list can still
change between requests.

The marker must start the PR body on its own line. The detail response must confirm the same
repository, acceptance branch, head and main commit. A matching open draft is reused. Creating
a draft or returning an open PR to draft requires a committed `ci.pr_write_intent`. Only a
confirmed draft readback advances to quick checks. If the write or readback is interrupted,
inspect the recorded operation, job marker, branch and current PR before reconciling the
`uncertain` job. A pending job from an older version without a recorded branch can reuse a
confirmed draft but cannot issue an unconfirmed write automatically.

开发回执会记录验收分支和两端提交。控制器按任务标记查找所有状态的 PR，单次最多检查
1,000 条。多页时复查首页。超出上限、同一标记重复、分页冲突或原编号失去标记时停止。
网络查询与远端操作之间仍可能发生变化。

已有草稿需核对详情后复用。新建或转回草稿前，先提交 SQLite 写入意图，回读确认后才进入快检。
若发送或回读中断，请按 `pr_write_intent`、分支、任务标记和实际 PR 状态人工核对。
旧版未记录分支的待处理任务可复用核实后的草稿，不能自动重发结果不明的写入。

#### Follow-up events / 补充要求

Only development consumes a new event version. Before a review or verification dispatch and before the merge request, the controller compares the live SQLite job with the checked snapshot. A follow-up committed before the send marker invalidates the old verdict and CI evidence. The same job returns to development. Replaying an identical event has no effect on the version.

Once the send marker commits, a later event cannot recall the request. The controller reads the PR back. An unconfirmed merge remains `uncertain`. For a confirmed merge with unprocessed input, inspect `events_after_merge` and the recorded merge SHA. The controller keeps the new input on the same job without issuing a second merge or reporting it as covered by the old verification.

只有开发阶段接收新版本。审查、核验派发前和写入合并发送标记前，控制器在 SQLite 事务中比较任务快照。标记落盘前已写入的新要求会使旧审查和 CI 结果失效，原工单返回开发阶段。相同事件重复投递不会增加版本号。

发送标记落盘后收到的补充无法撤回原请求。控制器先回读 PR。结果不明时停在 `uncertain`。若已合并且仍有未处理要求，检查 `events_after_merge` 和合并提交。补充仍归原任务，不重复合并，也不会用旧核验结果认定新要求已完成。

A numbered Feishu follow-up is bound to the original job inside the ingestion transaction. A closed or replaced job cannot receive a new event or spawn a replacement through this path. An exact retry of a previously recorded event still resolves to its original job.

A terminal issue update records an intent with the expected issue revision. The controller checks the returned issue ID, status, description and revision. If the reply is lost or inconsistent, inspect `finish_intent` on the `uncertain` job and reconcile the remote issue before deciding what remains. Check `events_after_finish` for a supplement during the write and `events_during_cancellation` for one during cancellation. Neither path automatically restarts development.

带工单号的飞书补充只会写入原任务。任务已结束或被替换时，新的补充会被拒绝，不会另建任务。已经入库的同一事件重试会匹配原记录。

远端关单前先记录拟写入的结果和工单修订号。回复丢失或字段不符时，检查 `uncertain` 任务中的 `finish_intent`，核对远端工单后再判断剩余工作。关单期间收到补充会标出 `events_after_finish`，取消期间收到补充会标出 `events_during_cancellation`。两种情况都不会自动重新派发。

---

## License

MIT — see [LICENSE](LICENSE).
