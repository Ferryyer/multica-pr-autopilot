---
name: member-handoff
description: 为成员私有开发 Agent 完成真实环境验证，并通过远端分支或增量 Git bundle 交接项目工单和审查返工。
---

# 成员开发交接

在本人有权访问的仓库完成工单实现。核对工单绑定仓库、目标分支和已有 PR，返工沿用原 PR 的目标与源分支。按工单在真实环境或浏览器验证用户路径，运行仓库要求的测试，记录实际结果与待核验项。只分享获准交付的源码。把本地绝对路径、HOME 用户名、凭据、业务原始数据及现场日志留在私有环境。

固定可信远端目标分支的 base 与待交付分支的完整 head SHA。逐提交检查 `base..head` 的完整文件树与 blob，包含合并带入和后来删除的内容。命中后在本人任务分支清理历史并重扫。二进制、压缩包、图片与 LFS 指针需核实来源及载荷，只交付可分享的材料。

## 路径 A · 有目标仓库推送权限

用 `git push` 推送本次任务分支。回读目标远端的分支及完整 SHA，和本地核对一致。用 UTF-8 评论文件记录目标分支、源分支、完整 SHA、验证结果，以及已有 PR 的链接。在工单工作目录发送评论，成功后把工单移到 `started_3`（推送中）。

```sh
"$MULTICA_CLI_PATH" issue comment add "$issue" --content-file ./handoff.md &&
"$MULTICA_CLI_PATH" issue status "$issue" started_3
```

## 路径 B · 成员无法推送到目标仓库

在工单工作目录运行已从可信来源取得的 `tools/prepare_handoff_bundle.py`。将下列变量设为实际值，`repo` 指向本人的干净工作树，`summary` 是不含私有信息的一行真实测试摘要。确保 `origin` 的目标分支跟踪引用已与工单绑定仓库核对。输出使用工作目录内尚未存在的文件名。

```sh
python3 "$tool" --repo "$repo" --issue "$issue" \
  --target-branch "$target" --head-ref "$head_ref" \
  --output-bundle ./handoff.bundle --output-comment ./handoff.md \
  --test-summary "$summary"
```

工具检查历史、验证增量 bundle 并生成 `bundle-handoff` 评论。若采用等价手工流程，先确认工作树干净且非 detached HEAD，确认 base 是 head 的严格祖先并完成全历史自检。用私有权限执行 `git bundle create <bundle> refs/heads/<head_ref> ^<base>`，以 `git bundle verify` 和 `git bundle list-heads` 核对前置对象和唯一导出 ref，再计算 SHA-256。评论 JSON 包含 `issue`、`target_branch`、`base`、`head_ref`、`head`、`bundle_filename`、`bundle_sha256`、`commit_count`、`test_summary`，文件名只写 basename。

使用工具打印的上传命令或以下等价命令。评论触发的 Multica 运行按运行时要求用 `--parent` 回复当前线程。附件上传成功后才切换到 `started_3`。留待控制器派审，严禁直接切到 `in_review`。

```sh
"$MULTICA_CLI_PATH" issue comment add "$issue" --content-file ./handoff.md --attachment ./handoff.bundle &&
"$MULTICA_CLI_PATH" issue status "$issue" started_3
```

## 收到 `review-handback`

核对 `issue`、`repository`、`pr`、`head` 与当前工单和原 PR。对照 `findings` 逐项在本人真实仓库复现与修复，并在涉及的真实环境或浏览器重验。处理原 PR 分支最新提交，复跑相关测试，记录各阻断项和实际验证结果。修复后有推送权限走 A，否则走 B 交接同一 PR 源分支和新的 head。确认提交或附件已送达后，再把工单推回 `started_3`。
