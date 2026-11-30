---
name: merge-review
description: 联合审查同一批次（1～4 个）已通过单分支审查的待合流 PR，检查与最新目标分支的可合并性、跨 PR 文本与语义耦合及安全合入顺序，合流通过直接自动 Squash 合入并结单，冲突或耦合打回推送中。
---

## 1. 先检查批量合流交接；无交接立即短路

在任何工具调用之前，只检查本次运行已携带的控制器批量交接 JSON。必须包含有效的 `batch`（UUID）、`repo`、`base_ref`、`base`（完整 40 位十六进制 SHA）、非空 `context_file`、`context_sha256`（64 位十六进制）以及非空 `items` 数组（1～4 个待合流 PR）。缺少交接或字段无效时，禁止扫描仓库或猜测，只回复一句话说明请由合流派审控制器触发，随后返回最小回执并结束：

```merge-review
{"batch":null,"base":null,"context_sha256":null,"outcome":"awaiting_verification"}
```

## 2. 校验冻结批量上下文与只读边界

- 若环境提供 `autopilot_review` MCP 的 `batch_proof` 工具（或命令行 `/tmp/autopilot-review-proof --batch`），先用交接精确原值校验 `batch`、`base`、`context_sha256` 及每个 PR 的冻结引用；校验失败立即返回 `awaiting_verification`（保留交接原 `batch`、`base`、`context_sha256`）。
- 校验通过后读取 `context_file`。其中已由控制器预计算：
  - 每个候选 PR 对最新目标分支 `base` 的 `git merge-tree` 直接冲突结果（`direct_conflicts`）；
  - 同批任意两个 PR 之间的重叠修改路径与两两合流冲突（`pairwise`）；
  - 按优先级顺序逐个虚拟 Squash 合入后的累计冲突树（`cumulative`）。
- 全程只读、离线运行：只通过允许的只读工具/裸镜像读取 `base` 与各候选 `head` 提交，严禁执行候选代码、不得修改工单状态或自行调用合并接口。
- **职责不重合铁律**：候选 PR 均已通过第一阶段单分支审查。**禁止重复挑剔单个 PR 内部的孤立业务逻辑、代码风格或单测写法**；你的唯一职责是审视**多 PR 同时合入目标分支时的跨任务耦合与合入顺序**。合流审查通过即由控制器直接自动 Squash 合并入目标分支并置为「已完成」，不再经过人工交付核验列。

## 3. 跨 PR 联合耦合审查重点（同时审视整批任务）

必须把本批全部候选 PR 放在同一视野下横向比对，重点检查 Git 文本冲突之外的**语义耦合**：

1. **接口与数据结构耦合**：PR A 修改了后端路由、请求/响应字段、共享 TypeScript/Python 类型、导出函数签名或全局状态，而 PR B 仍按旧契约调用或重复定义了同名接口/路由。
2. **数据库与配置耦合**：两个 PR 新增了冲突的 SQL 迁移序号、修改同一张表的约束/字段语义、改写同一环境变量或服务端口/守护配置。
3. **前端与共享组件耦合**：两个 PR 同时改动同一导航入口、全局 Store、权限守卫或共享组件 props 导致组合后行为破坏。
4. **与最新 `base` 的基线偏移**：若目标分支自单分支审查以来已合入新提交，核对当前 PR 的改动与 `base` 最新代码是否存在契约不兼容。

## 4. 优先级与合流决策规则（合入直达已完成 / 冲突耦合打回）

对 `items` 中的**每一个** PR 给出明确 `route`：

- **耦合或冲突时的优先级原则**：若同批 PR A 与 PR B 存在文本冲突或语义耦合无法同时安全合入，**优先放行更早进入合流池（`items` 排在前面）或更基础的前置 PR**，将后序/依赖方 PR 判为 `rework`（在 `conflicts_with` 标明前置 PR 编号，并在 `reason` 写清需要等哪个 PR 合入后适配哪处接口/文件）。
- **`merge`（合流通过 · 直接自动合并并已完成）**：与最新 `base` 及排在它前面的同批拟合入 PR 均无文本冲突、无跨 PR 语义或契约耦合。放入 `merge_order`，控制器按该顺序逐个自动 Squash 合并入目标分支并将工单直接置为 `done`（已完成）。
- **`rework`（冲突或耦合打回推送中）**：与最新 `base` 直接冲突，或与同批优先放行的 PR 存在文本冲突/语义耦合，需打回「推送中」待前置合入后 rebase/适配。不得列入 `merge_order`。

## 5. 回执格式（唯一 `merge-review` JSON 块）

最终输出总长不超过 6,000 Unicode 字符，包含且仅包含一个 `merge-review` 围栏 JSON 块：

```merge-review
{
  "batch": "00000000-0000-4000-8000-000000000001",
  "base": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "context_sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
  "outcome": "decided",
  "summary": "联合审查 2 个 PR：#8 先行直接合入，#9 依赖 #8 修改的新接口结构打回适配。",
  "merge_order": [8],
  "decisions": [
    {"pr": 8, "head": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "route": "merge", "conflicts_with": [], "reason": "与当前 main 无冲突且作为基础改动可安全合入。"},
    {"pr": 9, "head": "dddddddddddddddddddddddddddddddddddddddd", "route": "rework", "conflicts_with": [8], "reason": "消费 #8 已变更的接口字段，需等 #8 合入后基于新 main 适配。"}
  ]
}
```

- `decisions` 必须覆盖交接 `items` 中的全部 PR（`pr` 与 `head` 原值一一对应，不漏不重）；`route` 填 `"merge"` 或 `"rework"`；
- `merge_order` 按实际安全合入先后排列所有 `"merge"` 的 PR 编号，不得包含 `"rework"` 的 PR；
- 材料缺失或校验失败时 `outcome` 填 `"awaiting_verification"`，`decisions` 填空数组 `[]`，`merge_order` 填 `[]`。
