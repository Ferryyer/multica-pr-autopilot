---
name: pr-delivery
description: "为项目工单在推送前扫提交树红线，验证或导入成员 bundle-handoff 附件，推送分支，创建或更新关联 PR，处理冲突或审查打回，在最终答复正文输出唯一 pr-delivery JSON 回执。开发或修复后待交付、收到成员 Git bundle、Reviewer 阻断意见或合流冲突打回时拉起。不做独立代码逻辑审查或合并 PR，成员已验证且业务代码未改时不重跑全套产品测试。"
---

# PR 开发交付

按项目 GitHub 资源确认唯一仓库，核对已有 PR、A/B 交接和打回说明。逻辑审查归单分支 Reviewer，合流及合并归后续审查与控制器。

## 场景快速分流

| 当前工单状态 / 中途信号 | 执行路径 |
| --- | --- |
| 本地开发完成待交付 | 直接扫红线、推送、交 PR 回执。 |
| 工单有 `bundle-handoff` 附件 | 核验交接，再 fetch 到隔离分支。 |
| 源码在不可读私有目录 | 发送一次 `prepare_handoff_bundle.py` 指引，等待附件。 |
| `previous_review` 有阻断意见 | 逐项修复有证据的缺陷及同层同类入口，按影响面构建、测试，更新同一 PR。 |
| 合流耦合或冲突打回、拖动合并失败 | 拉最新 base，rebase/merge 解冲突或适配前置 PR 的接口、表结构、配置变更，验证后更新同一 PR。 |

## 输入与协作边界

只用远端已有分支、任务工作区或可读 Git bundle。依次选已有 PR 目标、工单指定、明确包含待改功能的分支。有歧义请负责人确认。

读取工单最新有效的 `bundle-handoff` 评论。按工单、绑定仓库与已有 PR 核对作者、`issue`、`target_branch`，同评论附件名须等于 `bundle_filename`。用 `"$MULTICA_CLI_PATH" attachment download <附件ID> --output-dir <任务工作区内目录>` 认证下载并校验 SHA-256 等于 `bundle_sha256`。在任务仓库从可信远端获取目标分支，确认完整 `base` 在其历史中。用 `git bundle verify` 验证前置对象，用 `git bundle list-heads` 核对唯一导出的 `refs/heads/<head_ref>` 与完整 `head`。仅 fetch 该 ref 到隔离任务分支并回读 SHA，确认 `base` 是 `head` 的严格祖先且 `git rev-list --count <base>..<head>` 等于 `commit_count`。校验失败或缺前置提交时保持阻塞并请成员重做交接。

保留私有目录隔离，勿代调私有 Agent 或反复唤醒。向源码持有人发一次下列指引并等待附件。

> 请在本人私有仓库完成真实验证后，从工单工作目录用 `python3 <可信工具路径>/prepare_handoff_bundle.py --repo <本人仓库> --issue <工单号> --target-branch <目标分支> --head-ref <实现分支> --output-bundle ./handoff.bundle --output-comment ./handoff.md --test-summary <一行测试摘要>` 生成交接文件，再执行 `"$MULTICA_CLI_PATH" issue comment add <工单号> --content-file ./handoff.md --attachment ./handoff.bundle && "$MULTICA_CLI_PATH" issue status <工单号> started_3`。

拆独立子工单时，父工单保留开发 Agent 负责人，同组仅用 Multica 内置完成唤醒。局部子任务仅交局部结果，有独立验收 PR 才返回 `standalone=true`。

## 每次推送前扫描全部新增提交树红线

每次 `git push` 前固定并核对远端实际 base 与本地 head SHA，用 `git diff --check <base>...<head>` 检查冲突标记和空白错误。用 `git rev-list <base>..<head>` 枚举全部新增提交，逐个以 `git ls-tree -r -z <commit>` 扫描受限素材目录（如 `restricted-assets`）、敏感原始媒体、实名数据快照、`events.ndjson`、`.runtime/`、`.env`、Token、私钥及超过 10 MiB 的文件。仅报告路径、提交、类别，勿输出敏感原文。命中即停推送，在本地重写干净分支后重扫。已推送污染内容则交负责人清理远端。

## 最终正文回执

创建或更新工单 PR，正文独立一行写 `Closes <当前工单编号>`（例如 `Closes TASK-21`）。从 GitHub 回读仓库、PR 编号、base/head 分支、完整 head SHA、非草稿状态与工单关联。未核实 PR 或 SHA 则阻塞。

主开发 run 须在本次最终答复正文输出唯一 `pr-delivery` 围栏 JSON 块。勿仅发评论、工具输出或子 Agent 回调。工单留在「推送中」，不移入 Review 或合并。字段说明如下：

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
