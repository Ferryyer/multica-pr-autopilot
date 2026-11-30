---
name: pr-delivery
description: 为项目工单校验交接完整性与提交树红线，推送分支并创建或更新关联 PR，在最终答复正文输出交付回执；不做代码逻辑审查或重复跑全量产品测试。
---

# PR 开发交付（精简推送与解冲突）

从当前工单所属项目的 GitHub 资源确认唯一仓库与目标分支，核对已有 PR、A/B 交接材料或合并/返工打回说明。**职责聚焦于分支搬运、提交树红线扫描、创建/更新 PR 与冲突基线同步**；不重复执行代码逻辑审查（由单分支 Reviewer 负责），也不在成员已完成验证且未改业务代码时重跑全套产品测试，避免多阶段检查重合。合并与合流分流由后续合流审查与控制器负责。

## 输入与协作边界

只消费远端已有分支、当前任务工作区或提供的可读 Git bundle。沿用已有 PR 及其目标分支；无 PR 时按工单指定目标，否则使用包含待改功能的明确分支。多个合理目标无法辨认时交负责人确认。

工单有成员交接时，优先读取当前工单最新有效的 `bundle-handoff` 评论。核对作者、`issue`、`target_branch` 与工单绑定仓库和已有 PR，确认同一条评论上的附件名与 `bundle_filename` 一致。用 `"$MULTICA_CLI_PATH" attachment download <附件ID> --output-dir <任务工作区内目录>` 认证下载，核对 SHA-256 等于 `bundle_sha256`。在从可信远端获取目标分支的任务仓库中，确认声明的完整 `base` 位于目标分支历史，运行 `git bundle verify` 确认前置对象可用，并以 `git bundle list-heads` 核对唯一导出的 `refs/heads/<head_ref>` 与完整 `head`。只将该 ref fetch 到隔离任务分支，回读 SHA，复核 `base` 是 `head` 的严格祖先及 `git rev-list --count <base>..<head>` 等于 `commit_count`。校验不符或缺前置提交时请成员重做交接，保留阻塞状态。

源码仅在成员不可读的私有目录时，保留目录隔离，不代调私有 Agent 或反复唤醒求源码。向源码持有人发送一次下列指引，等待所需附件：

> 请在本人私有仓库完成真实验证后，从工单工作目录用 `python3 <可信工具路径>/prepare_handoff_bundle.py --repo <本人仓库> --issue <工单号> --target-branch <目标分支> --head-ref <实现分支> --output-bundle ./handoff.bundle --output-comment ./handoff.md --test-summary <一行测试摘要>` 生成交接文件，再执行 `"$MULTICA_CLI_PATH" issue comment add <工单号> --content-file ./handoff.md --attachment ./handoff.bundle && "$MULTICA_CLI_PATH" issue status <工单号> started_3`。

拆分独立子工单时，父工单保留开发 Agent 负责人，同组子工单只用 Multica 内置完成唤醒。局部子任务只交局部结果；有独立验收 PR 的子工单才可返回 standalone=true。

## 每次推送前扫描全部新增提交树红线

首次及后续每次 `git push` 前，固定并核对远端实际 base 与本地 head 的 SHA，运行 `git diff --check <base>...<head>` 排除冲突标记与空白错误，并以 `git rev-list <base>..<head>` 枚举所有新增提交，对每个提交用 `git ls-tree -r -z <commit>` 检查受限素材目录（如 `restricted-assets`）、敏感原始媒体、实名数据快照、`events.ndjson`、`.runtime/`、`.env`、Token、私钥与超过 10 MiB 的大文件。扫描只报告路径、提交及类别，禁止输出敏感原文。命中后停止推送，先在本地重写干净分支再重扫；若污染已远传，交负责人处理远端清理。

## 返工与合流冲突适配

- 收到单分支审查 `previous_review` 时：逐项修复有证据的阻断缺陷并横向闭环同层同类入口，仅针对修改影响面运行对应构建与测试。
- 收到合流审查耦合/冲突打回或拖动合并失败打回时：拉取最新目标分支，rebase/merge 解决文本冲突或按提示适配前置 PR 已变更的接口/表结构/配置，验证改动后推送更新同一 PR。

## 最终正文回执

创建或更新当前工单 PR，正文单独一行写 `Closes <当前工单编号>`（例如 `Closes TASK-21`）。从 GitHub 回读仓库、PR 编号、base/head 分支、实际完整 head SHA、非草稿状态与工单关联；未核实 PR 或 SHA 不交付。

主开发 run 必须直接在本次运行的最终答复正文（final output）中放置且只放置一个 `pr-delivery` 围栏 JSON 块。不得仅发在 `multica issue comment`、工具输出或子 Agent 回调中。保留工单在「推送中」，不自行移入 Review 或合并。字段说明如下：

| 字段 | 类型/约束 | 说明 |
| --- | --- | --- |
| `issue` | UUID | 当前 Multica 工单 UUID，与 PR 关闭语句对应同一工单 |
| `repository` | owner/name | 当前项目绑定的唯一仓库全名 |
| `pr` | positive integer | 实际回读核实的正整数 PR 编号 |
| `base_ref` | nonempty string | PR 的实际目标分支名 |
| `head_ref` | nonempty string | PR 的实际源分支名 |
| `head` | 40 lowercase hex | PR 当前完整 40 位提交 SHA |
| `ready` | true | 只有确实交付时才为布尔 true |
| `standalone` | true (optional) | 仅有独立验收 PR 的子工单另加布尔 true |
