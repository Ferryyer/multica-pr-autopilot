"""Opt-in notices for delivery issues left behind by the review controller."""

from datetime import datetime
import hashlib
import json
import re
import subprocess
import time
from urllib.parse import quote
from uuid import UUID

from relay import encoded
from team_review import ACTIVE, READY, SHA, GitHubRead, TeamReview, check_run_pages, handed_back, output, read_block

RETRY_SECONDS = 300
TERMINAL = {"completed", "failed", "cancelled"}
PR_OR_CI = "waiting_for_pr_or_ci"
MESSAGES = {
    "delivery_receipt_missing": "最新开发交付运行没有可用的交付回执。请在运行最终答复正文中输出与工单和 PR 一致的 "
                                "`pr-delivery` 回执，仅写在评论里无法触发派审。",
    "owner_required": "此 PR 仍有审查事项等待负责人裁决，请由负责人处理后再推进派审。",
    "waiting_for_new_delivery": "上轮审查返工已达上限并交回。请在交回后产生一次新的开发交付运行，以开启下一轮派审。",
    "pr_unavailable": "交付回执对应的 PR 不可见或尚未打开，请核对 PR 并确认它处于打开状态。",
    "pr_draft": "交付回执对应的 PR 仍为草稿，标为可审查后才能派审。",
    "pr_base": "PR 的目标分支不符合项目派审配置，请核对 PR 的目标分支。",
    "pr_link": "PR 正文缺少有效的工单关联，请在独立一行添加 `Closes <工单编号>`。",
    "pr_head": "PR 当前提交与交付回执不一致，请在新的开发交付运行中回报当前提交。",
    "ci": "当前提交的必过 GitHub Actions 检查尚未通过派审校验，请查看 PR 的检查结果。",
    "local_baseline": "当前提交未通过本地基线门禁（含空白或冲突标记、受限目录、超大文件或私钥头），请清理后重新推送。",
}


class ReviewNotices:
    def __init__(self, relay, github=None, clock=time.time):
        self.relay = relay
        self.native = relay.native
        self.gh = github or GitHubRead()
        self.clock = clock
        self.policy = relay.config["team_review"]
        self.status = self.policy.get("delivery_status", READY)

    def tick(self):
        default = self.policy.get("status_notices", False)
        default_options = default if isinstance(default, dict) else {}
        projects = {}
        for project_id, project in self.policy["projects"].items():
            setting = project.get("status_notices", default)
            if setting is True or isinstance(setting, dict):
                opts = setting if isinstance(setting, dict) else {}
                grace = opts.get("grace_seconds", default_options.get("grace_seconds", 90))
                if type(grace) is not int or grace < 0:
                    raise ValueError("status_notices.grace_seconds must be a nonnegative integer")
                projects[project_id] = (project, grace)
        if not projects:
            return

        now = self.clock()
        with self.relay.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS team_review_notices (
                issue_id TEXT NOT NULL, developer_run_id TEXT NOT NULL, head_key TEXT NOT NULL,
                reason_code TEXT NOT NULL, project_id TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('observing','intent','posted')),
                first_seen REAL NOT NULL, next_check_at REAL NOT NULL,
                PRIMARY KEY(issue_id, developer_run_id, head_key, reason_code)
            )""")
            pending = db.execute("""SELECT * FROM team_review_notices
                                    WHERE state='intent' AND next_check_at <= ?""", (now,)).fetchall()
        for row in pending:
            if row["project_id"] in projects:
                self.observe(row["issue_id"], self.reconcile, row, now)
        for project_id, (project, grace) in projects.items():
            self.observe(None, self.scan, project_id, project, grace)

    def observe(self, issue_id, action, *args):
        try:
            action(*args)
        except Exception as error:
            with self.relay.db() as db:
                self.relay.fact(db, "review_notices.unconfirmed", issue_id,
                                {"error_type": type(error).__name__})

    def scan(self, project_id, project, grace):
        offset = 0
        while True:
            page = self.native.cli("issue", "list", "--status", self.status, "--project", project_id,
                                   "--limit", "100", "--offset", str(offset))
            issues = page["issues"] if isinstance(page, dict) else page
            for issue in issues:
                self.observe(issue["id"], self.consider, issue, project_id, project, grace)
            has_more = page["has_more"] if isinstance(page, dict) else len(issues) == 100
            if not issues or not has_more:
                return
            offset += len(issues)

    def latest_run(self, issue, project_id, project):
        if (issue.get("workspace_id") != self.relay.config["workspace_id"]
                or issue.get("project_id") != project_id or issue.get("status") != self.status
                or issue.get("assignee_type") != "agent" or issue.get("assignee_id") != project["developer"]):
            return None
        with self.relay.db() as db:
            if db.execute("""SELECT 1 FROM team_review WHERE issue=?
                             AND state IN ('preparing','intent','running','uncertain','result_intent','scope_stale')
                             LIMIT 1""", (issue["id"],)).fetchone():
                return None
        runs = [run for run in self.native.cli("issue", "runs", issue["id"])
                if run.get("agent_id") == project["developer"]]
        if not runs or any(run.get("status") in ACTIVE for run in runs):
            return None
        run = runs[0]  # Native history is newest first, as in TeamReview.scan.
        if (run.get("status") in TERMINAL and run.get("kind") == "direct"
                and run.get("issue_id") == issue["id"] and run.get("workspace_id") == issue["workspace_id"]
                and run.get("id")):
            return run
        return None

    def receipt(self, issue, run, project, require_branches):
        if run["status"] != "completed":
            return None
        try:
            value = read_block(output(run), "pr-delivery")
        except (ValueError, TypeError, AttributeError):
            return None
        if (value.get("issue") != issue["id"] or value.get("repository") != project["repository"]
                or value.get("ready") is not True or type(value.get("pr")) is not int or value["pr"] < 1
                or not isinstance(value.get("head"), str) or not SHA.fullmatch(value["head"])
                or issue.get("parent_issue_id") and value.get("standalone") is not True):
            return None
        if require_branches and any(not isinstance(value.get(k), str) or not 0 < len(value[k].strip()) <= 2000
                                    for k in ("base_ref", "head_ref")):
            return None
        return value

    def consider(self, issue, project_id, project, grace):
        run = self.latest_run(issue, project_id, project)
        if run is None:
            return
        require_branches = project.get("require_branch_receipt", self.policy.get("require_branch_receipt", False))
        delivery = self.receipt(issue, run, project, require_branches)
        key = (issue["id"], run["id"], delivery["head"] if delivery else "no-head")
        if delivery is None:
            reason = message = "delivery_receipt_missing"
        else:
            base_ref = delivery.get("base_ref") if project.get("review_all_bases") else project["branch"]
            if require_branches and delivery["base_ref"] != base_ref:
                base_ref = None
            reason = message = self.cycle_reason(key, delivery, base_ref)
            if reason is None:
                grace_elapsed = self.reserve_probe(key, project_id, run, grace)
                if grace_elapsed is None:
                    return
                message = self.github_reason(key, issue, project, delivery, require_branches, grace_elapsed)
                if message is None:
                    return
                reason = message if message in {"delivery_receipt_missing", "owner_required",
                                                "waiting_for_new_delivery"} else PR_OR_CI
        content = MESSAGES[message]
        if message == "pr_link" and re.fullmatch(r"[A-Z0-9][A-Z0-9-]{0,31}-[0-9]{1,12}", issue["identifier"]):
            content = content.replace("<工单编号>", issue["identifier"])
        self.publish(issue, project_id, project, key, reason, content)

    def cycle_reason(self, key, delivery, base_ref):
        if not isinstance(base_ref, str) or not base_ref:
            return None
        with self.relay.db() as db:
            rows = db.execute("""SELECT * FROM team_review WHERE issue=? AND repository=? AND pr=?
                                 AND base_ref=? AND result <> '' ORDER BY rowid DESC""",
                              (key[0], delivery["repository"], delivery["pr"], base_ref)).fetchall()
        last_handback = None
        for row in rows:
            if handed_back(row):
                if last_handback is None:
                    last_handback = row
            elif json.loads(row["result"]).get("outcome") == "owner":
                return "owner_required"
        if last_handback and key[1] in json.loads(last_handback["claim"]).get("prior_runs", []):
            return "waiting_for_new_delivery"
        return None

    def reserve_probe(self, key, project_id, run, grace):
        """Reserve the next GitHub read before doing I/O, including on failures and restarts."""
        now = self.clock()
        with self.relay.db() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT * FROM team_review_notices
                                 WHERE issue_id=? AND developer_run_id=? AND head_key=?""", key).fetchall()
            if any(row["state"] != "observing" or row["next_check_at"] > now for row in rows):
                return None
            first_seen = rows[0]["first_seen"] if rows else now
            completed_at = run.get("completed_at")
            completed = datetime.fromisoformat(completed_at.replace("Z", "+00:00")) if completed_at else None
            grace_until = (min(first_seen, completed.timestamp()) if completed and completed.tzinfo else first_seen) + grace
            next_check = min(grace_until, now + RETRY_SECONDS) if now < grace_until else now + RETRY_SECONDS
            db.execute("""INSERT INTO team_review_notices VALUES (?,?,?,?,?,'observing',?,?)
                          ON CONFLICT DO UPDATE SET next_check_at=excluded.next_check_at""",
                       (*key, PR_OR_CI, project_id, first_seen, next_check))
        return now >= grace_until

    def github_reason(self, key, issue, project, delivery, require_branches, grace_elapsed):
        repo, number, head = delivery["repository"], delivery["pr"], delivery["head"]
        prefix = f"repos/{repo}"
        try:
            pr = self.gh(f"{prefix}/pulls/{number}")
        except subprocess.CalledProcessError as error:
            if re.search(r"\(HTTP 404\)", error.stderr or ""):
                return "pr_unavailable" if grace_elapsed else None
            raise
        if pr.get("number") != number or pr.get("state") != "open":
            return "pr_unavailable" if grace_elapsed else None
        if pr.get("draft") is True:
            return "pr_draft"
        base_ref = pr["base"]["ref"]
        all_bases = project.get("review_all_bases", False)
        if not base_ref or (not all_bases and base_ref != project["branch"]):
            return "pr_base" if grace_elapsed else None
        if any((pr[side].get("repo") or {}).get("full_name") != repo for side in ("head", "base")):
            return "pr_unavailable" if grace_elapsed else None
        if pr["head"]["sha"] != head:
            return "pr_head" if grace_elapsed else None
        if require_branches and (delivery["base_ref"], delivery["head_ref"]) != (base_ref, pr["head"].get("ref")):
            return "delivery_receipt_missing"
        if all_bases:
            reason = self.cycle_reason(key, delivery, base_ref)
            if reason:
                return reason
        closes = re.compile(r"\s*(?:closes|fixes|resolves)\s+" + re.escape(issue["identifier"]) + r"\s*[.!]?\s*", re.I)
        if not any(closes.fullmatch(line) for line in (pr.get("body") or "").splitlines()):
            return "pr_link"
        if not grace_elapsed:
            return None

        base = pr["base"]["sha"]
        if all_bases:
            # In all-bases mode only the README-only path requires verified CI to dispatch.
            if not (project.get("readme_only_docs") and pr.get("changed_files") == 1):
                return None
            comparison = self.gh(f"{prefix}/compare/{base}...{head}")
            if [(f["filename"], f["status"]) for f in comparison.get("files", [])] != [("README.md", "modified")]:
                return None
            ref = quote(project["branch"], safe="/")
            base = self.gh(f"{prefix}/git/ref/heads/{ref}")["object"]["sha"]
        if project.get("local_baseline_check") and not project.get("checks"):
            with self.relay.db() as db:
                rejected = db.execute(
                    """SELECT 1 FROM facts WHERE job=? AND kind='team_review.local_baseline_rejected'
                       AND json_extract(data, '$.head')=? LIMIT 1""",
                    (issue["id"], head),
                ).fetchone()
            return "local_baseline" if rejected else None
        pages = self.gh(f"{prefix}/commits/{head}/check-runs?filter=all&per_page=100", paginate=True)
        checks = check_run_pages(pages)
        if checks is None:
            return None
        # Use the controller's read-only CI proof check, which only needs self.gh.
        return None if TeamReview.trusted_checks(self, project, checks, pr, base) else "ci"

    @staticmethod
    def marker(key, reason):
        digest = hashlib.sha256(encoded([*key, reason]).encode()).hexdigest()
        return f"<!-- review-notice:{digest} -->"

    def publish(self, issue, project_id, project, key, reason, message):
        identity = (*key, reason)
        with self.relay.db() as db:
            existing = db.execute("""SELECT state FROM team_review_notices WHERE issue_id=?
                                     AND developer_run_id=? AND head_key=? AND reason_code=?""", identity).fetchone()
        if existing and existing["state"] != "observing":
            return

        path = f"/api/issues/{UUID(key[0])}/comments"
        content = f"派审提示：{message}\n\n{self.marker(key, reason)}\n"
        preview = self.native.api("POST", path + "/trigger-preview", {"content": content})
        agents = preview["agents"]
        if not isinstance(agents, list):
            raise ValueError("invalid comment trigger preview")
        suppressed = {str(UUID(agent["id"])) for agent in agents}
        # The current developer may be absent from the preview (for example, while unavailable).
        suppressed.add(str(UUID(project["developer"])))

        # Recheck the issue and latest delivery after the previews, just before sending.
        current = self.native.cli("issue", "get", key[0])
        run = self.latest_run(current, project_id, project)
        if not run or run["id"] != key[1] or current.get("revision") != issue.get("revision"):
            return
        now = self.clock()
        with self.relay.db() as db:
            changed = db.execute("""INSERT INTO team_review_notices VALUES (?,?,?,?,?,'intent',?,?)
                ON CONFLICT DO UPDATE SET state='intent', next_check_at=excluded.next_check_at
                WHERE state='observing'""", (*identity, project_id, now, now)).rowcount
        if not changed:
            return
        self.native.api("POST", path, {"content": content, "suppress_agent_ids": sorted(suppressed)})
        self.mark_posted(identity)

    def mark_posted(self, identity):
        with self.relay.db() as db:
            db.execute("""UPDATE team_review_notices SET state='posted' WHERE issue_id=?
                          AND developer_run_id=? AND head_key=? AND reason_code=? AND state='intent'""", identity)

    def reconcile(self, row, now):
        key = (row["issue_id"], row["developer_run_id"], row["head_key"])
        identity = (*key, row["reason_code"])
        with self.relay.db() as db:
            changed = db.execute("""UPDATE team_review_notices SET next_check_at=? WHERE issue_id=?
                AND developer_run_id=? AND head_key=? AND reason_code=? AND state='intent' AND next_check_at <= ?""",
                                 (now + RETRY_SECONDS, *identity, now)).rowcount
        if changed:
            marker = self.marker(key, row["reason_code"])
            comments = self.native.cli("issue", "comment", "list", key[0], "--roots-only")
            if any(marker in (comment.get("content") or "").splitlines() for comment in comments):
                self.mark_posted(identity)
            # A missing marker cannot prove the prior request never reached the server.
