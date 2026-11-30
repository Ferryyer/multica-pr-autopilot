# 团队 PR 审查

团队配置使用独立 SQLite 库和固定的 workspace ID。在已有 relay 进程所用的成员环境运行 `relay.py --config <private-config> serve`；原个人流程继续使用自己的配置和数据库。各 Project 绑定唯一仓库、可信分支、开发 Agent 和必过检查。Reviewer 运行在同一台 CPU、同一 Linux 用户下的禁网只读 Codex 运行时，读取 relay 私有 Git 镜像，不复制 GitHub 凭据。Reviewer 从指定 base 读取 REVIEW.md 并验证哈希。

将 `templates/REVIEW.md` 放入每个仓库的可信主分支，将 `templates/pr-check.yml` 复制为 `.github/workflows/pr-check.yml`。基础检查核对准确的 PR base 和 head、Git 对象可读性、diff 空白错误及下述文件策略。项目已有测试时另配其检查。PR 更改必需工作流时转人工审核，避免候选内容自行改变门禁。

各开发 Agent 采用 `instructions/delivery.md`。PR 正文中的关闭语句和已完成的原生 Multica 开发 run 回执必须指向同一工单。子 Agent 回调和本地子工单完成不会登记 Review；可独立验收的子工单需明确标记。父任务的局部依赖使用 Multica 内置的子工单完成唤醒。以同一完成条件另建 wakeup 会多排一次父工单运行。

模板校验：`python3 tools/check_delivery_skill.py`，默认只读，失败返回非零状态；检查 frontmatter 的 `name`/`description`、回执字段表中的类型与说明，以及包含 frontmatter 的全文不超过 6000 个 Unicode 字符、description 不超过 1024 字符。6000 是本仓的编辑预算，不是服务端容量声明。为避免 CI 引入 YAML 依赖，frontmatter 只接受这两个单行字段，值使用普通文本或 JSON 双引号字符串，不接受 YAML 块、别名或嵌套结构。此校验不代替行为审查或全提交树敏感资产扫描。

可选本地同步：`python3 tools/check_delivery_skill.py --sync-to <已存在的本地技能目录>/SKILL.md`，仅在校验通过后原子复制，内容相同不重写；不会导入 Multica 技能库、改 Agent 绑定或重启服务。线上同步须另有现场授权并回读验证，本地复制成功不代表线上生效。隔离回归：`python3 -m unittest discover -s tests -p test_delivery_skill.py -v`。

relay 定时对账 GitHub Ready、检查和 head。即使多次观察到同一 SHA，也仅有一个持久认领。派审前核对当前 Project 的仓库、Ref、指定 workflow、Reviewer handler 及人工验收阶段。Reviewer 由移入 Review 的原生 handoff 启动。私有镜像准备可重试；若状态变更的响应丢失，按唯一交接备注去工单运行历史读回。缺少原生运行或状态写入结果不明会保留记录，供负责人核对。

Reviewer 使用 `instructions/pr-reviewer.md` 的回执。完成后 relay 重查 PR，旧 head 结果不推进状态。两次可局部修复的返工之后，剩余阻断交负责人。确认通过推进到团队工作流的「待人工验收」。由验收人核对后关闭工单，GitHub 合并由仓库流程处理。

隔离回归：`python3 -m unittest discover -s tests -p test_team_review.py -v`。

候选证据协议（默认关闭）：见 `docs/review-evidence/design.md` 与 `protocol.md`。候选指令只在 `instructions/review-evidence/`，不自动安装。静态通过仍进入原人工验收，不代表产品交付。

## 共用控制器配置与漏回执诊断

`team_review.delivery_status` 默认为 `in_progress`，可设为团队的推送阶段（例如 `started_3`）。`team_review.require_branch_receipt` 默认为 `false`，旧回执可省略 `base_ref` 和 `head_ref`。设为 `true` 时，两个字段都必须为非空字符串。项目项可用同名布尔值覆盖全局设置。回执提供的分支名和 `head` SHA 均须与 GitHub PR 一致。启用 `review_all_bases` 时，分支名以 PR 实际目标为准。

例如，在既有私有配置的 `team_review` 对象中设置：

```json
{"delivery_status": "started_3", "require_branch_receipt": true}
```

控制器保留需求 `source_hashes` 防篡改和 `check_older_prs` 冲突预演；启用上述配置无需维护另一条代码分支。`ApprovedMerge` 对工单使用 `--pr-auto-complete off` 的既有逻辑保持不变，避免原生 PR 完成事件绕过证据门禁。本次仓库修改不切换任何现场服务；上线前仍按运维分册备份私有配置与状态库，并固定 release SHA。

在指定交付阶段，控制器从配置的开发 Agent 已完成的原生 `direct` 和 `comment` 运行中按时间倒序查找交付回执。后续问答若缺少合规回执，同一交付周期内较早的回执仍可派审。查找在本工单最近一次有效派审记录的 `prior_runs` 边界停止，返工或交回前的运行留在原周期。准备中（`preparing`）或已失效（`stale`）的记录沿用已有周期边界。基线前进或工单范围编辑导致审查失效时，当前周期的回执可在通过原有校验和去重门禁后重新派审。有同一工单的开发 Agent 运行处于排队、派发、运行或等待本地目录状态时，控制器等待该运行结束。合规回执对应的 GitHub PR 或 CI 暂未就绪、或 head SHA 已过期时，继续等待该交付更新。

当前周期内没有合规回执时，`facts` 为最新一条符合范围的已完成运行记录 `team_review.delivery_receipt_missing`。`job` 为工单 UUID，`data` 仅含 `run_id` 和固定原因码。事务按 `(issue_id, run_id)` 去重，重启和重复轮询也沿用该记录。

启用 `recover_missing_handoff` 的项目中，若误入审查的工单收到无交接的 `awaiting_verification` 回执，控制器先校验项目绑定和恢复记录，再检查当前交付周期。已有合规回执，PR 已就绪且可信 CI 通过，并且派审记录允许认领时，控制器以 `suppress_run: true` 回到交付阶段，并在同轮轮询重新校验、准备镜像和冻结上下文，再正式派审。其余符合恢复条件的工单随交付提示回到交付阶段并唤醒开发 Agent。恢复请求及成功记录的 `mode` 分别使用 `reuse_delivery_receipt` 或 `wake_developer`。同一次结果未确认的恢复沿用原工单版本和恢复方式，直到正式派审前只处理这一次恢复。

在本人的私有诊断终端中查询（不要上传数据库或查询结果）：

```sql
SELECT job AS issue_id, json_extract(data, '$.run_id') AS run_id,
       json_extract(data, '$.reason') AS reason
FROM facts WHERE kind = 'team_review.delivery_receipt_missing' ORDER BY id DESC LIMIT 30;
```

## 基线文件门禁与按路径扩展

基线在 `BASE...HEAD` 的新增、修改和类型变化文件上扫描 Git blob，禁用重命名检测以覆盖移入受限目录的文件。删除文件不读取内容。命中受限路径组件（默认 `restricted-assets` / `restricted_assets`，可通过 `RESTRICTED_PATHS` 环境变量配置，不区分大小写）立即失败，包含文本、图片和 LFS 指针。其他文件只要大于 **10 MiB** 就失败，文本也适用以避免靠扩展名或二进制启发式绕过；LFS 指针声明的对象尺寸也受此阈值约束。阈值和受限目录集合在模板内显式维护，修改需由可信分支审批。

尺寸合格的文件检查常见 PEM/PKCS/OpenSSH/PGP 私钥头部及 SSH2 加密私钥头部，只输出转义后的文件名和原因，不回显文件内容。扫描不导入或执行候选代码，不跟随工作树符号链接；遇到子模块等不支持的变更对象会失败。它仅检查最终差异中的文件，不能替代完整提交范围的人工隐私审查或通用 secret scanner，也不代表功能测试。

`baseline` 输出 `frontend` 和 `backend_local` 两个布尔字符串，按路径前缀计算，包含删除与重命名。可在同一 workflow 的 `jobs` 下添加如下段落，按实际仓库锁文件、运行时版本和测试命令调整：

```yaml
  frontend:
    needs: baseline
    if: needs.baseline.outputs.frontend == 'true'
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          persist-credentials: false
      - uses: actions/setup-node@v4 # 采用前请固定团队审核过的完整 action SHA
        with:
          node-version: '22'
          cache: npm
          cache-dependency-path: frontend/package-lock.json
      - working-directory: frontend
        run: |
          npm ci
          npm run build
          npm test -- --runInBand

  backend-local:
    needs: baseline
    if: needs.baseline.outputs.backend_local == 'true'
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          persist-credentials: false
      - uses: actions/setup-python@v5 # 采用前请固定团队审核过的完整 action SHA
        with:
          python-version: '3.12'
      - working-directory: backend/local
        run: |
          python -m pip install -r requirements.txt
          python -m unittest discover -s tests -v
```

依赖共享锁文件、根目录构建配置或公共模块的项目，应扩展路径判断，使这些变更也触发相应检查。按路径跳过的 job 不适合直接登记为控制器的恒定必过检查；需要强制产品测试时，增加一个总会运行的汇总 job 校验“相关路径已成功测试，其他路径允许跳过”，再将该稳定 check 名写入 `checks`。基线自身必须始终运行，不添加 workflow 级 `paths` 过滤，不使用 `pull_request_target` 执行候选代码。

## 已归档旧单仓 Project 的绑定核查

归档不等于解除仓库资源或控制器配置。迁移到团队共用项目后，逐一核对旧项目，避免它们重新恢复时仍指向旧仓库或重复接单：

1. 在本人有权访问的目标 workspace 中，用当前 CLI 的 `project list --help` 核对是否支持 `--archived`；支持则列出归档项，不支持时通过平台项目归档视图取得 UUID，再用 `project get` 读取。不要按标题猜 ID，也不要为了查看而恢复项目。
2. 用下列只读命令记录旧项目的 `archived_at`（或平台归档视图）、`github_repo` 资源 ID/URL/ref、workflow、未结束工单，以及私有 `team_review.projects` 中是否仍包含旧 UUID。与当前唯一仓库绑定逐项比对，不将私有资源详情提交到公开仓库。

   ```bash
   "$MULTICA_CLI_PATH" project get <旧项目UUID> --output json
   "$MULTICA_CLI_PATH" project resource list <旧项目UUID> --output json
   "$MULTICA_CLI_PATH" project workflow get <旧项目UUID> --output json
   "$MULTICA_CLI_PATH" issue list --project <旧项目UUID> --output json
   ```

3. 确认未结束工单、现存 PR 和人工验收归属均已交接，并保留旧绑定的私有备份。取得针对具体项目/资源的清理授权后，才执行 `"$MULTICA_CLI_PATH" project resource remove <旧项目UUID> <旧资源UUID>`，并同步清理对应私有控制器配置；不批量删除项目、不恢复归档、不改动新项目绑定。
4. 再次 `project resource list` 回读解除结果，核对当前项目恰有一个正确的 GitHub URL/ref、workflow 和 Reviewer handler，记录清理回执。配置或服务切换仍需单独的现场授权；本仓库 PR 只提供核查步骤，不表示已经清理线上绑定。

模板隔离回归：`python3 -m unittest discover -s tests -p test_pr_check.py -v`，只使用临时 Git 仓库和合成内容。
