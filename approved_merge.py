"""Merge a reviewed PR using its project-specific approval policy."""
from datetime import datetime
import json
from pathlib import PurePosixPath
import re
import subprocess
from urllib.parse import quote

import review_evidence

from team_review import GitHubRead, READY, SHA, TeamReview, review_checks


def merge_pr(route, head):
    response = subprocess.run([
        "gh", "api", "--method", "PUT", route + "/merge",
        "-f", "sha=" + head, "-f", "merge_method=squash",
    ], capture_output=True, text=True, timeout=45)
    if response.returncode and re.search(r"\(HTTP (403|404|405|409|422)\)", response.stderr):
        return {"merged": False}
    response.check_returncode()
    return json.loads(response.stdout)


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


MANUAL_REVIEW_LABELS = {"manual-review", "需要人工核验"}
MAJOR_DIRECTORIES = {
    ".github", "accounts", "auth", "authorization", "permissions", "billing",
    "deploy", "migrations", "nginx", "sql",
}
MAJOR_FILES = {
    "access", "access-control", "adapters", "assembly", "auth", "authorization",
    "education-bridge", "grader", "permissions", "policy", "publisher", "review",
    "scoring", "settings", "standard", "workflow", "workflow-bridge",
}


def sensitive_path(filename):
    path = PurePosixPath(filename.casefold())
    stem = path.stem.replace("_", "-")
    return (bool(MAJOR_DIRECTORIES.intersection(path.parts[:-1]))
            or stem in MAJOR_FILES or stem.startswith(("settings-", "dockerfile", "compose-"))
            or path.suffix in {".sql", ".tf"} or path.name.startswith(".env")
            or path.name in {"dockerfile", "docker-compose.yml", "docker-compose.yaml"}
            or path.name.startswith(("docker-compose.", "compose.")))


class ApprovedMerge:
    def __init__(self, relay, github=None, merge=None, *, settings=None):
        self.relay = relay
        self.native = relay.native
        self.settings = settings if settings is not None else relay.config["approved_merge"]
        self.github = github or GitHubRead()
        self.merge = merge or merge_pr
        repo = self.settings["repository"]
        self.project = self.settings["project"]
        self.acceptance = self.settings["acceptance"]
        self.enabled_at = timestamp(self.settings["enabled_at"])
        self.approval_mode = self.settings.get("approval_mode", "owner_comment")
        if self.approval_mode not in {"owner_comment", "risk_based", "review_pass", "drag_done"}:
            raise ValueError("invalid merge approval mode")
        # drag_done: never merge automatically. drag_approval adds the same drag gesture to
        # any mode (e.g. risk_based keeps auto-merging low-risk PRs). A person moving a
        # reviewed issue from acceptance to done approves it; "同意" comments still work.
        self.manual_only = self.approval_mode in {"owner_comment", "drag_done"}
        self.drag_enabled = self.approval_mode == "drag_done" or self.settings.get("drag_approval") is True
        # ["*"] lets any workspace member approve by dragging; agents never count.
        self.drag_approvers = set(self.settings.get("drag_approvers") or [self.settings["owner"]])
        self.drag_enabled_at = timestamp(self.settings.get("drag_enabled_at") or self.settings["enabled_at"])
        self.prefix = f"repos/{repo}"
        policy = relay.config["team_review"]
        if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
                or policy["projects"][self.project]["repository"] != repo
                or policy["pass_status"] != self.acceptance or policy["owner"] != self.settings["owner"]):
            raise ValueError("approval must use the scoped review workflow")
        self.delivery_status = policy.get("delivery_status", READY)
        self.developer = policy["projects"][self.project].get("developer")
        with relay.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS approved_project_merges (
                claim TEXT NOT NULL, comment TEXT NOT NULL, issue TEXT NOT NULL,
                acceptance_event TEXT NOT NULL, spec TEXT NOT NULL, state TEXT NOT NULL,
                merge_sha TEXT, PRIMARY KEY(claim, comment)
            )""")

            db.execute("""CREATE TABLE IF NOT EXISTS approved_merge_risk (
                claim TEXT NOT NULL, head TEXT NOT NULL,
                needs_owner INTEGER NOT NULL CHECK(needs_owner IN (0, 1)),
                PRIMARY KEY(claim, head)
            )""")
            # Done issues already judged at this revision; avoids timeline polling every tick.
            db.execute("""CREATE TABLE IF NOT EXISTS approved_merge_drag_seen (
                issue TEXT PRIMARY KEY, revision INTEGER NOT NULL
            )""")

    def in_scope(self, issue):
        return (issue["workspace_id"] == self.relay.config["workspace_id"]
                and issue["project_id"] == self.project)

    def waiting_for_owner(self, issue):
        return (self.in_scope(issue) and issue["status"] == self.acceptance
                and (not self.manual_only or self.assigned_owner(issue)))

    def assigned_owner(self, issue):
        return issue["assignee_type"] == "member" and issue["assignee_id"] == self.settings["owner"]

    def acceptance_event(self, issue_id):
        events = self.native.cli("issue", "timeline", issue_id)
        latest = next((event for event in reversed(events) if event.get("action") == "status_changed"), None)
        if latest and latest["details"]["to"] == self.acceptance:
            return latest
        return None

    def approval(self, issue_id, event):
        after = max(self.enabled_at, timestamp(event["created_at"]))
        comments = self.native.cli("issue", "comment", "list", issue_id)
        owner_comments = [c for c in comments if c.get("issue_id") == issue_id
                          and c.get("author_type") == "member" and c.get("author_id") == self.settings["owner"]
                          and not c.get("source_task_id") and not c.get("parent_id")
                          and timestamp(c["created_at"]) > after]
        latest = max(owner_comments, key=lambda c: (timestamp(c["created_at"]), c["id"]), default=None)
        if latest and latest.get("revision") == 1 and (latest.get("content") or "").strip() == "同意":
            return latest["id"]
        return None

    def reviewed(self, issue_id):
        valid_targets = {self.acceptance}
        merge_cfg = self.relay.config["team_review"].get("merge_review") or {}
        if merge_cfg.get("status"):
            valid_targets.add(merge_cfg["status"])
        verified_bases = None
        with self.relay.db() as db:
            row = db.execute("""SELECT * FROM team_review WHERE repository=? AND issue=?
                ORDER BY rowid DESC LIMIT 1""", (self.settings["repository"], issue_id)).fetchone()
            if row and row["state"] == "complete" and row["result"]:
                claim_id = json.loads(row["claim"]).get("claim")
                has_table = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='merge_review_items'"
                ).fetchone()
                if has_table and claim_id:
                    mr = db.execute("""SELECT verified_bases FROM merge_review_items
                        WHERE claim=? AND state='manual_confirm' ORDER BY rowid DESC LIMIT 1""",
                                    (claim_id,)).fetchone()
                    if mr and mr["verified_bases"]:
                        verified_bases = json.loads(mr["verified_bases"])
        if not row or row["state"] != "complete" or not row["result"]:
            return None
        claim = json.loads(row["claim"])
        result = json.loads(row["result"])
        if (result["outcome"] != "pass" or result["claim"] != claim["claim"]
                or claim["project"] != self.project or claim["target"] not in valid_targets):
            return None
        sources = review_evidence.claim_sources(claim)
        current = self.native.cli("issue", "get", issue_id)
        if not sources or sources != review_evidence.source_hashes(current):
            return None
        completion = {}
        if "evidence_contract" in claim:
            # A static pass permits owner approval, not an assertion that the
            # requested delivery has been verified. Legacy claims stay legacy.
            completion["delivery_ready"] = (result.get("evidence") or {}).get("readiness") == "ready"
        if verified_bases:
            completion["verified_bases"] = verified_bases
        return {**{key: row[key] for key in ("repository", "pr", "base_ref", "base", "head")},
                "claim": claim["claim"], "checks": claim["checks"], "issue_sources": sources, **completion}

    def route(self, spec):
        return f"{self.prefix}/pulls/{spec['pr']}"

    def matches(self, pr, spec):
        return (pr["number"] == spec["pr"] and pr["head"]["sha"] == spec["head"]
                and pr["base"]["ref"] == spec["base_ref"]
                and all((pr[side].get("repo") or {}).get("full_name") == spec["repository"]
                        for side in ("head", "base")))

    def acceptable_pr(self, pr, spec):
        allowed_bases = set(spec.get("verified_bases") or ()) | {spec["base"]}
        return (self.matches(pr, spec) and pr["state"] == "open" and pr["draft"] is False
                and pr["mergeable"] is True and pr["base"]["sha"] in allowed_bases)

    def major_change(self, pr):
        return (any(label["name"].casefold() in MANUAL_REVIEW_LABELS for label in pr["labels"])
                or pr["changed_files"] >= 20 or pr["additions"] + pr["deletions"] >= 500)

    def needs_owner(self, pr, spec):
        if self.approval_mode != "risk_based":
            return self.manual_only
        if self.major_change(pr):
            return True
        pages = self.github(f"{self.route(spec)}/files?per_page=100", paginate=True)
        files = [file for page in pages for file in page]
        if not files or len({file["filename"] for file in files}) != pr["changed_files"]:
            return True
        return any(sensitive_path(file["filename"]) or sensitive_path(file.get("previous_filename") or "")
                   for file in files)

    def cached_risk(self, spec):
        with self.relay.db() as db:
            row = db.execute("SELECT needs_owner FROM approved_merge_risk WHERE claim=? AND head=?",
                             (spec["claim"], spec["head"])).fetchone()
        if row is not None:
            return bool(row["needs_owner"])
        pr = self.github(self.route(spec))
        if not self.matches(pr, spec):
            return True  # A different PR revision cannot populate this review's cache.
        manual = (pr["base"]["sha"] != spec["base"] or pr["state"] != "open"
                  or self.needs_owner(pr, spec))
        self.cache_risk(spec, manual)
        return manual

    def cache_risk(self, spec, manual):
        with self.relay.db() as db:
            db.execute("""INSERT INTO approved_merge_risk VALUES (?, ?, ?)
                ON CONFLICT(claim, head) DO UPDATE SET needs_owner=excluded.needs_owner""",
                       (spec["claim"], spec["head"], int(manual)))

    def automatic_approval(self, event):
        if timestamp(event["created_at"]) >= self.enabled_at:
            return "review-pass:" + event["id"]
        return None

    def checks_green(self, spec):
        project_cfg = self.relay.config["team_review"]["projects"][self.project]
        required = project_cfg["checks"]
        local_only = bool(project_cfg.get("local_baseline_check")) and not required
        if not spec["checks"] and not local_only:
            return self.approval_mode == "owner_comment"
        if self.approval_mode == "owner_comment" and local_only:
            return True
        pages = self.github(f"{self.prefix}/commits/{spec['head']}/check-runs?filter=all&per_page=100",
                            paginate=True)
        checks = [check for page in pages for check in page["check_runs"]]
        if required and not review_checks(checks, required, spec["head"]):
            return False
        if not all(any(check["id"] == proof["id"] and check["head_sha"] == spec["head"]
                       and (self.approval_mode == "owner_comment" or check["status"] == "completed")
                       and check["conclusion"] == "success" for check in checks) for proof in spec["checks"]):
            return False
        if self.approval_mode == "owner_comment":
            return True
        latest = {}
        for check in checks:
            key = (check["app"]["slug"], check["name"])
            if check["head_sha"] == spec["head"] and (key not in latest or check["id"] > latest[key]["id"]):
                latest[key] = check
        if any(check["status"] != "completed" or check["conclusion"] != "success"
               for check in latest.values()):
            return False
        combined = self.github(f"{self.prefix}/commits/{spec['head']}/status")
        return combined["total_count"] == 0 or combined["state"] == "success"

    def record(self, intent, state, merge_sha=None):
        with self.relay.db() as db:
            db.execute("UPDATE approved_project_merges SET state=?, merge_sha=? WHERE claim=? AND comment=?",
                       (state, merge_sha, intent["claim"], intent["comment"]))
            self.relay.fact(db, "approved_merge." + state, intent["issue"],
                            {"pr": json.loads(intent["spec"])["pr"], "merge_sha": merge_sha})

    def close_after_merge(self, intent):
        spec = json.loads(intent["spec"])
        pr = self.github(self.route(spec))
        merge_sha = pr.get("merge_commit_sha") or ""
        if not self.matches(pr, spec) or not pr["merged"] or not SHA.fullmatch(merge_sha):
            return
        target = quote(spec["base_ref"], safe="/")
        tip = self.github(f"{self.prefix}/git/ref/heads/{target}")["object"]["sha"]
        if tip != merge_sha:
            comparison = self.github(f"{self.prefix}/compare/{merge_sha}...{tip}")
            if comparison["status"] not in {"identical", "ahead"}:
                return
        issue_id = intent["issue"]
        issue = self.native.cli("issue", "get", issue_id)
        reviewed = self.reviewed(issue_id)
        # Old sent intents may lack newly introduced fields. Recover only those
        # fields from the same stored review; never weaken its other bindings.
        compatible = reviewed and (set(spec) <= set(reviewed)
                                   and set(reviewed) - set(spec) <= {"issue_sources", "delivery_ready", "verified_bases"}
                                   and all(reviewed.get(k) == v for k, v in spec.items()))
        if (not self.in_scope(issue) or not reviewed
                or not compatible
                or reviewed["issue_sources"] != review_evidence.source_hashes(issue)):
            return
        if self.waiting_for_owner(issue):
            event = self.acceptance_event(issue_id)
            if not event or event["id"] != intent["acceptance_event"]:
                return
            if reviewed.get("delivery_ready") is False:
                self.record(intent, "merged_pending_verification", merge_sha)
                return
            self.native.api("PUT", "/api/issues/" + issue_id, {
                "status": "done", "expected_revision": issue["revision"], "suppress_run": True,
            })
            issue = self.native.cli("issue", "get", issue_id)
        if issue["status"] == "done":
            self.record(intent, "done", merge_sha)

    def consider(self, issue):
        issue_id = issue["id"]
        spec = self.reviewed(issue_id)
        event = self.acceptance_event(issue_id) if spec else None
        if not event:
            return
        # Local owner authority takes precedence over risk evaluation and its API reads.
        comment = self.approval(issue_id, event) if self.assigned_owner(issue) else None
        manual = bool(comment) or self.manual_only
        if not comment:
            if manual or (self.approval_mode == "risk_based" and self.cached_risk(spec)):
                return
            comment = self.automatic_approval(event)
        if not comment:
            return
        with self.relay.db() as db:
            previous = db.execute("""SELECT state, comment FROM approved_project_merges
                WHERE claim=? OR (issue=? AND state='sent')""", (spec["claim"], issue_id)).fetchall()
        if any(row["state"] != "rejected" or row["comment"] == comment for row in previous):
            return
        if "delivery_ready" in spec:
            automation = self.native.cli("issue", "pull-requests", issue_id)["auto_complete"]
            if not isinstance(automation, dict) or type(automation.get("issue_disabled")) is not bool:
                raise ValueError("unconfirmed native PR completion setting")
            if automation.get("issue_disabled") is not True:
                # Native PR events must not bypass this consumer's evidence gate.
                self.native.cli("issue", "update", issue_id, "--pr-auto-complete", "off", "--no-start")
                return  # Re-read the flag and all approval bindings on the next tick.
        if not self.checks_green(spec):
            return
        current = self.native.cli("issue", "get", issue_id)
        current_event = self.acceptance_event(issue_id)
        if (current["revision"] != issue["revision"] or not self.waiting_for_owner(current)
                or not current_event or current_event["id"] != event["id"]
                or (manual and (not self.assigned_owner(current) or self.approval(issue_id, event) != comment))
                or (not manual and self.automatic_approval(event) != comment)):
            return
        pr = self.github(self.route(spec))
        # A moved base, closed PR or new manual label requires owner revalidation.
        # Persist this before other merge gates can return, including draft/conflict.
        if (not manual and self.approval_mode == "risk_based" and self.matches(pr, spec)
                and (pr["base"]["sha"] != spec["base"] or pr["state"] != "open"
                     or self.major_change(pr))):
            self.cache_risk(spec, True)
            return
        if not self.acceptable_pr(pr, spec):
            return
        # Neither a new requirement nor a newer review may reuse this approval.
        latest = self.native.cli("issue", "get", issue_id)
        if (latest["revision"] != current["revision"] or self.reviewed(issue_id) != spec
                or spec["issue_sources"] != review_evidence.source_hashes(latest)):
            return
        intent = {"claim": spec["claim"], "comment": comment, "issue": issue_id,
                  "acceptance_event": event["id"], "spec": json.dumps(spec)}
        # A lost response is reconciled from GitHub before any further merge attempt.
        with self.relay.db() as db:
            db.execute("""INSERT INTO approved_project_merges
                VALUES (:claim, :comment, :issue, :acceptance_event, :spec, 'sent', NULL)""", intent)
            self.relay.fact(db, "approved_merge.sent", issue_id, {"pr": spec["pr"], "comment": comment})
        outcome = self.merge(self.route(spec), spec["head"])
        if outcome.get("merged") is False:
            self.record(intent, "rejected")
        else:
            self.close_after_merge(intent)

    def observe(self, action, item):
        try:
            action(item)
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, KeyError) as error:
            with self.relay.db() as db:
                self.relay.fact(db, "approved_merge.unconfirmed", dict(item).get("issue", dict(item).get("id")),
                                {"type": type(error).__name__})

    def seen(self, issue):
        with self.relay.db() as db:
            db.execute("""INSERT INTO approved_merge_drag_seen VALUES (?, ?)
                ON CONFLICT(issue) DO UPDATE SET revision=excluded.revision""", (issue["id"], issue["revision"]))

    def bounce(self, issue, reason):
        """Return an unauthorized drag to acceptance without waking any agent."""
        self.native.api("PUT", "/api/issues/" + issue["id"], {
            "status": self.acceptance, "expected_revision": issue["revision"], "suppress_run": True,
            "assignee_type": "member", "assignee_id": self.settings["owner"],
        })
        with self.relay.db() as db:
            self.relay.fact(db, "approved_merge.drag_bounced", issue["id"],
                            {"reason": reason, "target": self.acceptance})
        self.native.cli("issue", "comment", "add", issue["id"], "--content",
                        "未合并，已退回交付核验：" + reason + "。处理后再次拖到「已完成」即视为同意合并。")

    def delivery_return_note(self, issue, spec, reason):
        pr_info = (f"PR #{spec['pr']}（{spec['repository']}，目标分支 {spec['base_ref']}，"
                   f"原审查 head {spec['head'][:12]}）") if spec else f"仓库 {self.settings['repository']} 关联 PR"
        return (
            f"【合并失败，自动打回交付中】成员已将 {issue.get('identifier') or issue['id']} 拖到「已完成」同意合并，"
            f"但 {pr_info} 合并未成功：{reason}。\n"
            f"请核对当前 PR 与目标分支状态并修复该阻塞项（如更新分支到最新目标分支并解决冲突、修复未通过的 CI 检查、"
            f"或恢复 PR 可合并状态），保持原有审查范围并通过必要测试。完成后在本次运行的最终答复正文输出唯一 "
            f"pr-delivery 围栏 JSON 回执，并保留工单在 {self.delivery_status}（推送中），由派审控制器重新派审；"
            f"不得自行移入 in_review 或 done，也不得自行合并。"
        )

    def return_to_delivery(self, issue, spec, reason):
        """Send a failed human drag-merge back to delivery so the delivery agent fixes it."""
        claim_id = spec.get("claim") if spec else None
        if claim_id:
            with self.relay.db() as db:
                self.relay.fact(db, "approved_merge.drag_return_requested", issue["id"],
                                {"claim": claim_id, "reason": reason, "target": self.delivery_status})
        note = self.delivery_return_note(issue, spec, reason)
        patch = {"status": self.delivery_status, "expected_revision": issue["revision"],
                 "suppress_run": False, "handoff_note": note}
        if self.developer:
            patch.update(assignee_type="agent", assignee_id=self.developer)
        else:
            patch.update(assignee_type="member", assignee_id=self.settings["owner"], suppress_run=True)
        self.native.api("PUT", "/api/issues/" + issue["id"], patch)
        with self.relay.db() as db:
            self.relay.fact(db, "approved_merge.drag_returned_to_delivery", issue["id"],
                            {"claim": claim_id, "reason": reason, "target": self.delivery_status})
        message = "合并失败，已自动打回推送中：" + reason + "。已交由开发交付处理并重新派审，通过后再次拖到「已完成」即可合并。"
        try:
            if self.developer:
                self.native.api("POST", f"/api/issues/{issue['id']}/comments",
                                {"content": message, "suppress_agent_ids": [self.developer]})
            else:
                self.native.cli("issue", "comment", "add", issue["id"], "--content", message)
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
            with self.relay.db() as db:
                self.relay.fact(db, "approved_merge.comment_unconfirmed", issue["id"], {"reason": reason})

    def drag_event(self, issue_id):
        events = self.native.cli("issue", "timeline", issue_id)
        latest = next((event for event in reversed(events) if event.get("action") == "status_changed"), None)
        details = (latest or {}).get("details") or {}
        if (latest and details.get("from") == self.acceptance and details.get("to") == "done"
                and timestamp(latest["created_at"]) >= self.drag_enabled_at):
            return latest
        return None

    def latest_review_row(self, issue_id):
        with self.relay.db() as db:
            return db.execute("""SELECT * FROM team_review WHERE repository=? AND issue=?
                ORDER BY rowid DESC LIMIT 1""", (self.settings["repository"], issue_id)).fetchone()

    def authorized_drag(self, event):
        return (event.get("actor_type") == "member"
                and ("*" in self.drag_approvers or event.get("actor_id") in self.drag_approvers))

    def consider_drag(self, issue):
        issue_id = issue["id"]
        row = self.latest_review_row(issue_id)
        if not row:
            return self.seen(issue)
        event = self.drag_event(issue_id)
        if not event:
            return self.seen(issue)
        if not self.authorized_drag(event):
            return self.bounce(issue, "只有有批准权限的成员拖到「已完成」才算同意合并（Agent 不算）")
        spec = self.reviewed(issue_id)
        if not spec:
            pr = self.github(f"{self.prefix}/pulls/{row['pr']}")
            if pr.get("merged"):
                return self.seen(issue)
            fallback = {"pr": row["pr"], "repository": row["repository"],
                        "base_ref": row["base_ref"], "head": row["head"],
                        "claim": json.loads(row["claim"]).get("claim")}
            return self.return_to_delivery(issue, fallback, "工单内容在审查后已变更或缺少有效通过审查，需重新交付并审查")
        comment = "drag:" + event["id"]
        with self.relay.db() as db:
            previous = db.execute("""SELECT state, comment FROM approved_project_merges
                WHERE claim=? OR (issue=? AND state='sent')""", (spec["claim"], issue_id)).fetchall()
        if any(r["state"] == "sent" for r in previous):
            return
        if any(r["state"] == "rejected" and r["comment"] == comment for r in previous):
            return self.return_to_delivery(issue, spec, "GitHub 拒绝合并")
        if any(r["state"] != "rejected" for r in previous):
            return self.seen(issue)
        pr = self.github(self.route(spec))
        if pr.get("merged"):
            return self.seen(issue)  # Already merged elsewhere; closing the issue needs no merge.
        if pr.get("mergeable") is None and pr.get("state") == "open":
            return  # GitHub is still computing mergeability; retry on the next tick.
        if not self.acceptable_pr(pr, spec):
            reason = ("PR 已关闭或变为草稿" if pr.get("state") != "open" or pr.get("draft") is not False
                      else "PR 有新提交，需重新审查" if not self.matches(pr, spec)
                      else "目标分支已前进，需更新分支后重新审查" if pr["base"]["sha"] != spec["base"]
                      else "PR 当前不可合并（可能有冲突）")
            return self.return_to_delivery(issue, spec, reason)
        if not self.checks_green(spec):
            return self.return_to_delivery(issue, spec, "所需 CI 检查未全部通过")
        latest = self.native.cli("issue", "get", issue_id)
        if (latest["revision"] != issue["revision"] or latest["status"] != "done"
                or self.reviewed(issue_id) != spec or self.drag_event(issue_id) != event):
            return  # Changed while checking; re-read everything next tick.
        intent = {"claim": spec["claim"], "comment": comment, "issue": issue_id,
                  "acceptance_event": event["id"], "spec": json.dumps(spec)}
        with self.relay.db() as db:
            db.execute("""INSERT INTO approved_project_merges
                VALUES (:claim, :comment, :issue, :acceptance_event, :spec, 'sent', NULL)""", intent)
            self.relay.fact(db, "approved_merge.sent", issue_id, {"pr": spec["pr"], "comment": comment})
        outcome = self.merge(self.route(spec), spec["head"])
        if outcome.get("merged") is False:
            self.record(intent, "rejected")
            return self.return_to_delivery(latest, spec, "GitHub 拒绝合并")
        self.close_after_merge(intent)

    def touched_since_drag_enabled(self, issue):
        stamp = issue.get("updated_at") or issue.get("created_at")
        return not stamp or timestamp(stamp) >= self.drag_enabled_at

    def drag_candidates(self):
        offset, candidates = 0, []
        with self.relay.db() as db:
            seen = dict(db.execute("SELECT issue, revision FROM approved_merge_drag_seen").fetchall())
        while True:
            page = self.native.cli("issue", "list", "--project", self.project, "--status", "done",
                                   "--limit", "100", "--offset", str(offset))
            issues = page["issues"]
            candidates.extend(issue for issue in issues if self.in_scope(issue)
                              and seen.get(issue["id"]) != issue["revision"]
                              and self.touched_since_drag_enabled(issue))
            if not issues or not page["has_more"]:
                return candidates
            offset += len(issues)

    def tick(self):
        with self.relay.db() as db:
            pending = db.execute("""SELECT * FROM approved_project_merges
                WHERE state='sent' AND json_extract(spec, '$.repository')=?""",
                (self.settings["repository"],)).fetchall()
        for intent in pending:
            self.observe(self.close_after_merge, intent)

        offset, candidates = 0, []
        while True:
            page = self.native.cli("issue", "list", "--project", self.project, "--status", self.acceptance,
                                   "--limit", "100", "--offset", str(offset))
            issues = page["issues"]
            candidates.extend(issue for issue in issues if self.waiting_for_owner(issue))
            if not issues or not page["has_more"]:
                break
            offset += len(issues)
        if candidates:
            review = TeamReview(self.relay, github=self.github)
            if review.project_binding(self.project, review.policy["projects"][self.project]):
                for issue in candidates:
                    self.observe(self.consider, issue)
        if self.drag_enabled:
            for issue in self.drag_candidates():
                self.observe(self.consider_drag, issue)
