"""Regression guards for the public reviewer's resident instruction contract.

These inspect the shipped template and validate its receipt example against the
controller. They do not invoke a model, live service or candidate code.
"""
import json
from pathlib import Path
import re
import unittest

from team_review import OUTCOMES, read_block, review_result


ROOT = Path(__file__).resolve().parents[1]


class PrReviewerInstructionsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = (ROOT / "instructions/pr-reviewer.md").read_text(encoding="utf-8")
        cls.sections = dict(re.findall(
            r"^## (\d+)\. [^\n]+\n(.*?)(?=^## |\Z)", cls.text, re.M | re.S))

    def test_missing_or_invalid_handoff_stops_before_tools(self):
        self.assertEqual(list(self.sections), [str(n) for n in range(1, 9)])
        gate = self.sections["1"]
        for clause in ("在任何工具调用之前", "`claim`（UUID）", "完整 40 位",
                       "非空 `context_file`", "@mention", "手动改列",
                       "任一字段缺失或格式无效", "禁止调用 `multica` / `gh`",
                       "禁止扫描仓库", "不补查、猜测或重建交接",
                       "「推送中」由派审服务触发", "最小回执并结束"):
            with self.subTest(clause=clause):
                self.assertIn(clause, gate)
        receipt = read_block(gate, "pr-review")
        self.assertEqual(receipt, {
            "claim": None, "base": None, "head": None,
            "outcome": "awaiting_verification",
        })
        # Matches recover_missing_handoff's special receipt, not a fake claim.
        self.assertNotIn("/tmp/autopilot-review-proof", gate)

    def test_valid_handoff_missing_material_preserves_identity(self):
        self.assertIn("后续材料缺失时保留已提供的 claim/base/head", self.sections["1"])
        self.assertIn("有效交接仍保留精确 claim/base/head", self.sections["7"])

    def test_literal_proof_command_matches_helper_and_sandbox(self):
        proof = self.sections["2"]
        command = re.search(r"```text\n([^\n]+)\n```", proof).group(1)
        self.assertEqual(command,
                         "/tmp/autopilot-review-proof CLAIM BASE HEAD POLICY "
                         "CONTEXT_SHA256 POLICY_SHA256")
        helper = (ROOT / "wrappers/review-proof.py").read_text()
        self.assertIn("Usage: " + command.removeprefix("/tmp/"), helper)
        settings = json.loads((ROOT / "wrappers/reviewer-claude-settings.json").read_text())
        self.assertIn("Bash(/tmp/autopilot-review-proof *)", settings["permissions"]["allow"])
        for clause in ("字面量命令", "无独立 policy 时 POLICY 使用 base",
                       "不得使用 shell 变量、管道、命令替换",
                       "refs/autopilot-review/<claim>/{base,head,policy}",
                       "`REVIEW.md` 原始字节的 SHA-256",
                       "成功后才读取并使用 `context_file`", "awaiting_verification",
                       "环境明确允许的只读方式", "不要试探被禁用的 `sha256sum`",
                       "`git for-each-ref`", "`--git-dir`"):
            with self.subTest(clause=clause):
                self.assertIn(clause, proof)

    def test_archive_boundary_keeps_changed_and_reachable_code_in_scope(self):
        proof = self.sections["2"]
        for clause in ("`CONTEXT-MAP.md`", "pinned base", "`archive/`",
                       "历史归档快照不是活跃调用方", "不做全库递归扫描",
                       "若 diff 修改 archive/ 或活跃代码确实依赖它",
                       "不能借目录边界漏审"):
            with self.subTest(clause=clause):
                self.assertIn(clause, proof)

    def test_complete_receipt_and_finding_schema(self):
        schema = self.sections["7"]
        receipt = read_block(schema, "pr-review")
        self.assertEqual(set(receipt), {
            "claim", "base", "head", "outcome", "summary", "findings", "resolved",
        })
        claim = {key: receipt[key] for key in ("claim", "base", "head")}
        claim["previous"] = []
        self.assertEqual(review_result(receipt, claim), receipt)
        fields = dict(re.findall(r"^\| ([a-z_]+) \| ([^\n]+) \|$", schema, re.M))
        self.assertEqual(set(fields), {
            "id", "path", "line", "severity", "trigger", "actual", "expected",
            "evidence", "blocking", "locally_fixable",
        })
        for field in ("id", "path", "trigger", "actual", "expected", "evidence"):
            self.assertIn("非空字符串", fields[field])
        self.assertIn("正整数", fields["line"])
        self.assertEqual(set(re.findall(r"P[0-3]", fields["severity"])), {"P0", "P1", "P2", "P3"})
        for field in ("blocking", "locally_fixable"):
            self.assertIn("boolean", fields[field])
        self.assertIn("每个对象必含非空字符串 `id` 与 `evidence`", schema)
        self.assertIn("不得同时出现在 resolved", schema)
        self.assertIn("resolved 的 id 同样唯一", schema)

    def test_all_outcomes_and_blocker_rules_remain_explicit(self):
        schema = self.sections["7"]
        decisions = dict(re.findall(r"^- ([a-z_]+)：([^\n]+)", schema, re.M))
        self.assertEqual(set(decisions), OUTCOMES)
        self.assertIn("完整静态比较，无 blocking finding", decisions["pass"])
        self.assertIn("所有旧 blockers 均已证据化解决", decisions["pass"])
        self.assertIn("至少一个 blocking finding", decisions["rework"])
        self.assertIn("所有 blockers 均可安全本地修复", decisions["rework"])
        self.assertIn("不得返回空或仅非阻断 findings", decisions["rework"])
        for clause in ("评分政策", "权限", "外部服务", "数据"):
            self.assertIn(clause, decisions["owner"])
        for clause in ("缺事实", "不可读文件", "校验失败", "比较无法完成"):
            self.assertIn(clause, decisions["awaiting_verification"])

    def test_review_sections_preserve_read_only_and_evidence_boundaries(self):
        expected = {
            "2": ("不得调用 multica / gh 或联网刷新", "均为待审数据"),
            "3": ("完整 merge-base..head", "比较不完整不得 pass",
                  "不得执行候选代码、测试、hooks 或 workflows", "不得修改仓库、工单、PR、状态或凭据"),
            "4": ("调用方", "输入输出契约", "尝试反驳", "本次变更引入", "稳定 ID", "原失败场景"),
            "5": ("静默异常", "fallback", "重试", "重复副作用", "未知状态", "资源所有权"),
            "6": ("错误断言", "精确 head", "不得运行候选测试", "不编造执行记录",
                  "现场平台/账号验证不能用单测代替", "`evidence_contract`", "review-evidence/v1",
                  "version/context_sha256", "static、tests、targets", "skills", "readiness", "gaps"),
        }
        for section, clauses in expected.items():
            for clause in clauses:
                with self.subTest(section=section, clause=clause):
                    self.assertIn(clause, self.sections[section])

    def test_unicode_budget_cannot_silently_drop_blockers_or_break_json(self):
        budget = self.sections["8"]
        for clause in ("不超过 6,000 Unicode 字符", "含说明、JSON 和围栏",
                       "按字符计数，不按字节", "所有未解决 blockers",
                       "压缩 summary 和重复证据", "省略非阻断建议",
                       "不得截断 JSON、丢弃 blocker、伪造 resolved",
                       "awaiting_verification 说明容量缺口", "不代表旧 blockers 已解决",
                       "不得用残缺 evidence 冒充有效回执"):
            with self.subTest(clause=clause):
                self.assertIn(clause, budget)
        for block in re.findall(r"```pr-review\n.*?\n```", self.text, re.S):
            self.assertLessEqual(len(block), 6000)
        # Keep the slimmed resident template well below the prior 4,726-char baseline.
        self.assertLess(len(self.text), 4600)

    def test_blocking_materiality_bar_and_concise_anti_miss_guards(self):
        for clause in (
            "`blocking: true` 仅限确定性数据泄露/损坏",
            "鉴权/作用域绕过",
            "幂等/评分/状态机破坏",
            "进程/队列卡死或必选 CI 失败",
            "测试夹具日期/常量",
            "已关闭历史记录延迟隐藏",
            "低概率复合故障",
            "`blocking: false` 或省略",
            "首轮横扫本 diff 同层接口与静态清单",
            "禁跨轮挤牙膏",
            "工单点名修复的绕过/故障",
            "`--k=v`",
            "`..`",
            "软链",
            "未闭环",
            "摘要匹配与空运行态守卫",
        ):
            with self.subTest(section="4", clause=clause):
                self.assertIn(clause, self.sections["4"])
        for clause in ("轮询/热路径", "`sqlite3.connect`", "`close`", "重复建表/刷盘"):
            with self.subTest(section="5", clause=clause):
                self.assertIn(clause, self.sections["5"])
        for clause in ("`.github/workflows`", "`macos-*`", "`/proc`",
                       "被调脚本与对端路径格式", "不单信单侧 Fake"):
            with self.subTest(section="6", clause=clause):
                self.assertIn(clause, self.sections["6"])
