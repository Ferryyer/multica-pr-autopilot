"""Joint batch merge & cross-PR coupling review lane (1-4 PRs per batch)."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
import time
from urllib.error import HTTPError
from urllib.parse import quote
import uuid

from approved_merge import MANUAL_REVIEW_LABELS, merge_pr, sensitive_path
from pr_conflicts import changed_paths, merge_tree
from relay import encoded
import review_evidence
from team_review import ACTIVE, READY, SHA, GitHubRead, _text, output, read_block, check_run_pages, review_checks

ROUTES = {"merge", "auto_merge", "manual_confirm", "rework"}
MERGE_ROUTES = {"merge", "auto_merge"}
OUTCOMES = {"decided", "awaiting_verification"}
IN_FLIGHT_BATCH = {"preparing", "intent", "running", "uncertain", "applying"}


def parse_merge_review(raw, payload):
    """Validate the joint batch receipt against the frozen batch claim."""
    value = read_block(raw, "merge-review")
    for key in ("batch", "base", "context_sha256"):
        if value.get(key) != payload[key]:
            raise ValueError(f"merge review {key} mismatch")
    outcome = value.get("outcome")
    if outcome not in OUTCOMES:
        raise ValueError("invalid merge review outcome")
    if outcome == "awaiting_verification":
        return {"outcome": "awaiting_verification", "summary": str(value.get("summary") or "合流审查材料待核验"),
                "merge_order": [], "decisions": []}
    if not _text(value.get("summary")):
        raise ValueError("missing merge review summary")
    decisions = value.get("decisions")
    order = value.get("merge_order")
    if not isinstance(decisions, list) or not isinstance(order, list):
        raise ValueError("missing decisions or merge_order")
    expected = {item["pr"]: item["head"] for item in payload["items"]}
    seen_prs = set()
    by_pr = {}
    for entry in decisions:
        if not isinstance(entry, dict):
            raise ValueError("decision must be an object")
        pr = entry.get("pr")
        head = entry.get("head")
        route = entry.get("route")
        reason = entry.get("reason")
        conflicts_with = entry.get("conflicts_with", [])
        if (type(pr) is not int or pr not in expected or pr in seen_prs
                or head != expected[pr] or route not in ROUTES or not _text(reason)
                or not isinstance(conflicts_with, list)
                or any(type(x) is not int or x == pr or x not in expected for x in conflicts_with)):
            raise ValueError("invalid per-PR merge decision")
        seen_prs.add(pr)
        by_pr[pr] = {"pr": pr, "head": head, "route": route, "reason": reason.strip(),
                     "conflicts_with": list(dict.fromkeys(conflicts_with))}
    if seen_prs != set(expected):
        raise ValueError("decisions must cover every batch item")
    if any(type(pr) is not int or pr not in expected for pr in order) or len(set(order)) != len(order):
        raise ValueError("invalid merge_order")
    for pr, dec in by_pr.items():
        if dec["route"] in MERGE_ROUTES:
            dec["route"] = "auto_merge"
        if dec["route"] == "auto_merge" and pr not in order:
            raise ValueError("merge PR missing from merge_order")
        if dec["route"] == "rework" and pr in order:
            raise ValueError("rework PR cannot appear in merge_order")
    return {"outcome": "decided", "summary": value["summary"].strip(),
            "merge_order": order, "decisions": [by_pr[item["pr"]] for item in payload["items"]]}


def materialize_batch(mirror_root, repo, base_ref, base, batch_id, items):
    """Fetch base + all candidate PR heads into bare mirror and compute merge trees."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("invalid repository binding")
    mirror = Path(mirror_root).resolve() / (repo.replace("/", "--") + ".git")
    mirror.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0")

    def bare_git(*args):
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
             "-c", "credential.helper=!gh auth git-credential", *args],
            text=True, timeout=120, env=env, stderr=subprocess.DEVNULL,
        ).strip()

    if not mirror.exists():
        bare_git("init", "--bare", str(mirror))
        mirror.chmod(0o700)
    if os.path.islink(mirror) or mirror.stat().st_uid != os.getuid() or mirror.stat().st_mode & 0o077:
        raise ValueError("untrusted review mirror")
    bare_git("check-ref-format", f"refs/heads/{base_ref}")
    prefix = f"refs/autopilot-merge/{batch_id}"
    fetches = [f"+refs/heads/{base_ref}:{prefix}/base"]
    for item in items:
        fetches.append(f"+refs/pull/{item['pr']}/head:{prefix}/pr-{item['pr']}")
    bare_git("-C", str(mirror), "fetch", "--no-tags", f"https://github.com/{repo}.git", *fetches)
    if bare_git("-C", str(mirror), "rev-parse", f"{prefix}/base") != base:
        raise ValueError("fetched base changed during batch preparation")
    for item in items:
        if bare_git("-C", str(mirror), "rev-parse", f"{prefix}/pr-{item['pr']}") != item["head"]:
            raise ValueError("fetched PR head changed during batch preparation")
    return str(mirror), compute_coupling(mirror, base, items)


def compute_coupling(mirror, base, items):
    """Run git merge-tree direct, pairwise and sequential squash simulations."""
    objects = Path(mirror).resolve() / "objects"
    with TemporaryDirectory(prefix="autopilot-merge-batch-") as scratch:
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0"}

        def git(*args, check=True):
            return subprocess.run(["git", "-C", scratch, "-c", "core.hooksPath=/dev/null", *args],
                                  env=env, capture_output=True, check=check, timeout=60)

        git("init", "--bare", "--quiet")
        (Path(scratch) / "objects/info/alternates").write_text(str(objects) + "\n")

        def squash_commit(parent, tree, label):
            return git("-c", "user.name=Merge Preview", "-c", "user.email=preview@example.invalid",
                       "commit-tree", tree, "-p", parent, "-m", label).stdout.decode().strip()

        per_pr = {}
        trees_on_base = {}
        paths_by_pr = {}
        for item in items:
            pr, head = item["pr"], item["head"]
            paths_by_pr[pr] = changed_paths(git, base, head)
            tree, conflicts = merge_tree(git, base, head)
            if not conflicts:
                trees_on_base[pr] = tree
            per_pr[pr] = {
                "pr": pr,
                "head": head,
                "changed_path_count": len(paths_by_pr[pr]),
                "changed_paths": sorted(paths_by_pr[pr])[:100],
                "direct_conflict_count": len(conflicts),
                "direct_conflicts": conflicts[:30],
            }

        pairwise = []
        for idx, first in enumerate(items):
            for second in items[idx + 1:]:
                p1, p2 = first["pr"], second["pr"]
                overlap = sorted(paths_by_pr[p1] & paths_by_pr[p2])
                after_first = []
                status = "first_conflicts_with_base"
                if p1 in trees_on_base:
                    tip = squash_commit(base, trees_on_base[p1], f"Preview PR #{p1}")
                    _, after_first = merge_tree(git, tip, second["head"])
                    status = "conflict" if after_first else ("overlap_clean" if overlap else "disjoint")
                pairwise.append({
                    "first_pr": p1, "second_pr": p2, "status": status,
                    "overlap_count": len(overlap), "overlap_paths": overlap[:30],
                    "conflict_count": len(after_first), "conflict_paths": after_first[:30],
                })

        cumulative = []
        tip = base
        for item in items:
            pr, head = item["pr"], item["head"]
            if per_pr[pr]["direct_conflicts"]:
                cumulative.append({"pr": pr, "status": "direct_conflict",
                                   "conflicts": per_pr[pr]["direct_conflicts"]})
                continue
            tree, conflicts = merge_tree(git, tip, head)
            if conflicts:
                cumulative.append({"pr": pr, "status": "conflicts_after_earlier_batch_prs",
                                   "conflicts": conflicts[:30]})
            else:
                tip = squash_commit(tip, tree, f"Cumulative PR #{pr}")
                cumulative.append({"pr": pr, "status": "clean", "conflicts": []})

        return {"per_pr": per_pr, "pairwise": pairwise, "cumulative": cumulative}


class MergeReview:
    """Batch merge & cross-PR coupling coordinator (1..4 reviewed PRs per run)."""

    def __init__(self, relay, github=None, merge=None, materializer=materialize_batch, clock=time.time):
        self.relay = relay
        self.native = relay.native
        self.policy = relay.config["team_review"]
        self.cfg = self.policy.get("merge_review") or {}
        self.enabled = bool(self.cfg.get("status") and self.cfg.get("reviewer"))
        self.status = self.cfg.get("status", "merge_review")
        self.reviewer = self.cfg.get("reviewer", "")
        self.batch_size = max(1, min(int(self.cfg.get("batch_size", 4)), 10))
        self.window_seconds = max(0, int(self.cfg.get("batch_window_seconds", 30)))
        self.delivery_status = self.policy.get("delivery_status", READY)
        self.pass_status = self.policy["pass_status"]
        # Default: merge review finishes directly to done without a separate human acceptance column.
        self.direct_merge = bool(self.cfg.get("direct_merge", self.pass_status == "done"))
        self.accepted_claim_targets = {self.status, self.pass_status} | set(self.cfg.get("legacy_targets") or ())
        self.gh = github or GitHubRead()
        self.merge = merge or merge_pr
        self.materializer = materializer
        self.clock = clock
        with relay.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS merge_review_pool (
                claim TEXT PRIMARY KEY, issue TEXT NOT NULL, project TEXT NOT NULL,
                repository TEXT NOT NULL, base_ref TEXT NOT NULL, pr INTEGER NOT NULL,
                head TEXT NOT NULL, first_seen REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS merge_review_batches (
                batch TEXT PRIMARY KEY, project TEXT NOT NULL, repository TEXT NOT NULL,
                base_ref TEXT NOT NULL, base TEXT NOT NULL, anchor_issue TEXT NOT NULL,
                state TEXT NOT NULL, payload TEXT NOT NULL, run TEXT, result TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS merge_review_items (
                batch TEXT NOT NULL, claim TEXT NOT NULL, issue TEXT NOT NULL,
                pr INTEGER NOT NULL, head TEXT NOT NULL, route TEXT, state TEXT NOT NULL,
                verified_bases TEXT NOT NULL DEFAULT '[]', merge_sha TEXT, reason TEXT,
                PRIMARY KEY(batch, claim)
            )""")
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

    def issue_path(self, issue_id):
        return "/api/issues/" + str(uuid.UUID(issue_id)) if _is_uuid(issue_id) else "/api/issues/" + issue_id

    def post_comment(self, issue_id, content, suppress=()):
        ids = [a for a in suppress if a]
        try:
            if ids:
                self.native.api("POST", f"{self.issue_path(issue_id)}/comments",
                                {"content": content, "suppress_agent_ids": ids})
            else:
                self.native.cli("issue", "comment", "add", issue_id, "--content", content)
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
            with self.relay.db() as db:
                self.relay.fact(db, "merge_review.comment_unconfirmed", issue_id, {})

    def tick(self):
        if not self.enabled:
            return
        with self.relay.db() as db:
            inflight = db.execute(
                "SELECT * FROM merge_review_batches WHERE state IN ('intent','running','uncertain','applying') ORDER BY rowid"
            ).fetchall()
        for row in inflight:
            self.observe(row["anchor_issue"], self.reconcile, row)
        for project_id, project in self.policy["projects"].items():
            self.observe(project_id, self.scan_project, project_id, project)

    def observe(self, job, action, *args):
        try:
            return action(*args)
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, KeyError) as error:
            with self.relay.db() as db:
                self.relay.fact(db, "merge_review.unconfirmed", job, {"type": type(error).__name__})

    def passed_claim(self, issue, project_id, project):
        with self.relay.db() as db:
            row = db.execute("""SELECT rowid, * FROM team_review WHERE repository=? AND issue=?
                ORDER BY rowid DESC LIMIT 1""", (project["repository"], issue["id"])).fetchone()
            if not row or row["state"] != "complete" or not row["result"]:
                return None
            claim = json.loads(row["claim"])
            result = json.loads(row["result"])
            if (result.get("outcome") != "pass" or result.get("claim") != claim.get("claim")
                    or claim.get("project") != project_id
                    or claim.get("target") not in self.accepted_claim_targets):
                return None
            done = db.execute("""SELECT 1 FROM merge_review_items WHERE claim=?
                AND state IN ('merged','manual_confirm','rework') LIMIT 1""", (claim["claim"],)).fetchone()
            if done:
                return None
        sources = review_evidence.claim_sources(claim)
        if not sources or sources != review_evidence.source_hashes(issue):
            return None
        return {
            "rowid": row["rowid"], "claim": claim["claim"], "issue": issue["id"],
            "identifier": issue.get("identifier", issue["id"]), "title": issue.get("title", ""),
            "revision": issue["revision"], "project": project_id, "repository": row["repository"],
            "pr": row["pr"], "base_ref": row["base_ref"], "reviewed_base": row["base"],
            "head": row["head"], "head_ref": claim.get("head_ref"), "checks": claim.get("checks", []),
            "issue_sources": sources,
            "delivery_ready": ((result.get("evidence") or {}).get("readiness") == "ready"
                               if "evidence_contract" in claim else True),
        }

    def scan_project(self, project_id, project):
        offset, issues = 0, []
        while True:
            page = self.native.cli("issue", "list", "--project", project_id, "--status", self.status,
                                   "--limit", "100", "--offset", str(offset))
            batch_page = page["issues"] if isinstance(page, dict) else page
            issues.extend(i for i in batch_page if i.get("workspace_id") == self.relay.config["workspace_id"])
            has_more = page["has_more"] if isinstance(page, dict) else len(batch_page) == 100
            if not batch_page or not has_more:
                break
            offset += len(batch_page)

        now = self.clock()
        by_target = {}
        for issue in issues:
            spec = self.passed_claim(issue, project_id, project)
            if not spec:
                continue
            with self.relay.db() as db:
                db.execute("""INSERT INTO merge_review_pool VALUES (?,?,?,?,?,?,?,?)
                    ON CONFLICT(claim) DO NOTHING""",
                           (spec["claim"], spec["issue"], project_id, spec["repository"],
                            spec["base_ref"], spec["pr"], spec["head"], now))
                seen = db.execute("SELECT first_seen FROM merge_review_pool WHERE claim=?",
                                  (spec["claim"],)).fetchone()["first_seen"]
            spec["first_seen"] = seen
            by_target.setdefault((spec["repository"], spec["base_ref"]), []).append(spec)

        for (repo, base_ref), candidates in by_target.items():
            with self.relay.db() as db:
                busy = db.execute("""SELECT 1 FROM merge_review_batches
                    WHERE repository=? AND base_ref=? AND state IN ('preparing','intent','running','uncertain','applying')
                    LIMIT 1""", (repo, base_ref)).fetchone()
            if busy:
                continue
            # Earlier pass rowid / PR order wins priority in coupling resolution.
            ordered = sorted(candidates, key=lambda s: (s["first_seen"], s["rowid"], s["pr"]))
            oldest_age = now - min(s["first_seen"] for s in ordered)
            if len(ordered) < self.batch_size and oldest_age < self.window_seconds:
                continue
            self.dispatch_batch(project_id, project, repo, base_ref, ordered[:self.batch_size])

    def risk_signals(self, repo, pr_obj, item):
        labels = [lbl["name"] for lbl in pr_obj.get("labels") or []]
        manual_label = any(name.casefold() in MANUAL_REVIEW_LABELS for name in labels)
        changed_files = int(pr_obj.get("changed_files") or 0)
        lines = int(pr_obj.get("additions") or 0) + int(pr_obj.get("deletions") or 0)
        pages = self.gh(f"repos/{repo}/pulls/{item['pr']}/files?per_page=100", paginate=True)
        files = [f for page in pages for f in page]
        incomplete = not files or len({f["filename"] for f in files}) != changed_files
        sensitive = sorted({
            f["filename"] for f in files
            if sensitive_path(f["filename"]) or sensitive_path(f.get("previous_filename") or "")
        })
        high_risk = manual_label or changed_files >= 20 or lines >= 500 or incomplete or bool(sensitive)
        return {
            "changed_files": changed_files, "changed_lines": lines, "labels": labels,
            "sensitive_paths": sensitive[:25], "incomplete_file_list": incomplete,
            "deterministic_high_risk": high_risk,
        }

    def return_item_to_delivery(self, issue_id, project, claim_id, pr_num, repo, base_ref, head, reason):
        current = self.native.cli("issue", "get", issue_id)
        if current.get("status") != self.status:
            return
        developer = project["developer"]
        note = (
            f"【合流审查未通过，打回推送中】PR #{pr_num}（{repo}，目标 {base_ref}，head {head[:12]}）"
            f"在合流审查阶段需调整：{reason}\n"
            f"请拉取最新 {base_ref} 分支，解决冲突或按上述耦合说明适配后更新同一 PR，在本次运行最终答复正文输出唯一 "
            f"pr-delivery 回执并保持在 {self.delivery_status}（推送中），由控制器重新派审。"
        )
        with self.relay.db() as db:
            self.relay.fact(db, "merge_review.returned_to_delivery", issue_id,
                            {"claim": claim_id, "pr": pr_num, "reason": reason})
        self.native.api("PUT", self.issue_path(issue_id), {
            "status": self.delivery_status, "expected_revision": current["revision"],
            "assignee_type": "agent", "assignee_id": developer, "suppress_run": False,
            "handoff_note": note,
        })
        self.post_comment(issue_id, f"合流审查未合入，已打回推送中：{reason}", suppress=[developer])

    def dispatch_batch(self, project_id, project, repo, base_ref, selected):
        ref = quote(base_ref, safe="/")
        base_sha = self.gh(f"repos/{repo}/git/ref/heads/{ref}")["object"]["sha"]
        if not SHA.fullmatch(base_sha):
            raise ValueError("invalid base branch tip")

        live_items = []
        risk_by_pr = {}
        for spec in selected:
            pr_obj = self.gh(f"repos/{repo}/pulls/{spec['pr']}")
            if (pr_obj.get("state") != "open" or pr_obj.get("draft") is not False
                    or pr_obj["head"]["sha"] != spec["head"] or pr_obj["base"]["ref"] != base_ref):
                reason = ("PR 已关闭或变为草稿" if pr_obj.get("state") != "open" or pr_obj.get("draft") is not False
                          else "PR 分支或提交已变化，需重新单分支审查")
                self.return_item_to_delivery(spec["issue"], project, spec["claim"], spec["pr"],
                                             repo, base_ref, spec["head"], reason)
                continue
            risk_by_pr[spec["pr"]] = self.risk_signals(repo, pr_obj, spec)
            live_items.append(spec)

        if not live_items:
            return "no_live_items"

        batch_id = str(uuid.uuid4())
        anchor = live_items[0]
        compact_items = [
            {"claim": s["claim"], "issue": s["issue"], "identifier": s["identifier"],
             "title": s["title"], "pr": s["pr"], "head": s["head"], "head_ref": s["head_ref"],
             "reviewed_base": s["reviewed_base"], "delivery_ready": s["delivery_ready"],
             "checks": s["checks"], "issue_sources": s["issue_sources"]}
            for s in live_items
        ]
        git_dir, coupling = self.materializer(self.policy["mirror_root"], repo, base_ref,
                                              base_sha, batch_id, compact_items)
        context = {
            "batch": batch_id, "repository": repo, "mirror_repository": Path(git_dir).name,
            "base_ref": base_ref, "base": base_sha,
            "items": [{**item, "risk_signals": risk_by_pr[item["pr"]],
                       "git_merge_preview": coupling["per_pr"][item["pr"]]} for item in compact_items],
            "pairwise": coupling["pairwise"], "cumulative": coupling["cumulative"],
        }
        context_bytes = encoded(context).encode()
        context_sha = hashlib.sha256(context_bytes).hexdigest()
        ctx_dir = Path(self.policy["mirror_root"]).resolve() / "review-context"
        ctx_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        ctx_path = ctx_dir / f"merge-batch-{batch_id}-{context_sha}.json"
        with NamedTemporaryFile(dir=ctx_dir, delete=False) as tmp:
            try:
                tmp.write(context_bytes)
                tmp.close()
                os.chmod(tmp.name, 0o600)
                Path(tmp.name).replace(ctx_path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)

        current_anchor = self.native.cli("issue", "get", anchor["issue"])
        if current_anchor.get("status") != self.status:
            return "anchor_moved"
        prior_runs = [r["id"] for r in self.native.cli("issue", "runs", anchor["issue"])]
        handoff = {
            "batch": batch_id, "project": project_id, "repo": repo,
            "mirror_repository": Path(git_dir).name, "git_dir": git_dir,
            "base_ref": base_ref, "base": base_sha,
            "context_file": str(ctx_path), "context_sha256": context_sha,
            "items": [{"claim": i["claim"], "issue": i["issue"], "identifier": i["identifier"],
                       "pr": i["pr"], "head": i["head"],
                       "deterministic_high_risk": risk_by_pr[i["pr"]]["deterministic_high_risk"],
                       "direct_conflicts": coupling["per_pr"][i["pr"]]["direct_conflicts"]}
                      for i in compact_items],
        }
        stored_payload = {**handoff, "full_items": compact_items, "risk_by_pr": {str(k): v for k, v in risk_by_pr.items()},
                          "coupling": coupling, "prior_runs": prior_runs}

        with self.relay.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO merge_review_batches VALUES (?,?,?,?,?,?,'intent',?,NULL,NULL)",
                       (batch_id, project_id, repo, base_ref, base_sha, anchor["issue"], encoded(stored_payload)))
            for item in compact_items:
                db.execute("INSERT INTO merge_review_items VALUES (?,?,?,?,?,NULL,'pending','[]',NULL,NULL)",
                           (batch_id, item["claim"], item["issue"], item["pr"], item["head"]))
            self.relay.fact(db, "merge_review.intent", anchor["issue"],
                            {"batch": batch_id, "prs": [i["pr"] for i in compact_items], "base": base_sha})

        try:
            self.native.api("PUT", self.issue_path(anchor["issue"]), {
                "status": self.status, "expected_revision": current_anchor["revision"],
                "assignee_type": "agent", "assignee_id": self.reviewer,
                "suppress_run": False, "handoff_note": encoded(handoff),
            })
        except HTTPError as err:
            if err.code in (409, 412):
                with self.relay.db() as db:
                    db.execute("UPDATE merge_review_batches SET state='stale' WHERE batch=?", (batch_id,))
                    db.execute("UPDATE merge_review_items SET state='skipped' WHERE batch=?", (batch_id,))
            raise
        return "dispatched"

    def set_batch_state(self, batch_id, anchor_issue, state, run_id=None, result=None):
        with self.relay.db() as db:
            db.execute("""UPDATE merge_review_batches
                          SET state=?, run=coalesce(?,run), result=coalesce(?,result)
                          WHERE batch=?""",
                       (state, run_id, encoded(result) if result is not None else None, batch_id))
            self.relay.fact(db, "merge_review." + state, anchor_issue,
                            {"batch": batch_id, "run": run_id, "outcome": result and result.get("outcome")})

    def reconcile(self, row):
        payload = json.loads(row["payload"])
        batch_id = row["batch"]
        anchor_id = row["anchor_issue"]
        if row["state"] == "applying":
            return self.apply_batch(row, payload, json.loads(row["result"]))

        runs = self.native.cli("issue", "runs", anchor_id)
        handoff_keys = ("batch", "project", "repo", "mirror_repository", "git_dir",
                        "base_ref", "base", "context_file", "context_sha256", "items")
        expected_note = encoded({k: payload[k] for k in handoff_keys})
        matches = [r for r in runs if r.get("agent_id") == self.reviewer
                   and r.get("handoff_note") == expected_note
                   and r["id"] not in payload.get("prior_runs", [])]
        if row["run"]:
            matches = [r for r in matches if r["id"] == row["run"]]
        if len(matches) != 1:
            self.set_batch_state(batch_id, anchor_id, "uncertain")
            return
        run = matches[0]
        if run["status"] in ACTIVE:
            if row["state"] != "running":
                self.set_batch_state(batch_id, anchor_id, "running", run["id"])
            return
        try:
            if run["status"] != "completed":
                raise ValueError("merge reviewer run did not complete")
            parsed = parse_merge_review(output(run), payload)
        except (ValueError, TypeError, KeyError) as err:
            fallback_msg = "已转阻塞待核查。" if self.direct_merge or self.pass_status == "done" else "转人工交付核验。"
            parsed = {"outcome": "awaiting_verification", "summary": f"合流审查回执无法校验（{err}），{fallback_msg}",
                      "merge_order": [], "decisions": []}
        self.set_batch_state(batch_id, anchor_id, "applying", run["id"], parsed)
        self.apply_batch(row, payload, parsed)

    def checks_ok(self, project, repo, number, head, recorded_checks):
        required = project.get("checks") or []
        local_only = bool(project.get("local_baseline_check")) and not required
        if not recorded_checks and not local_only:
            return False
        pages = self.gh(f"repos/{repo}/commits/{head}/check-runs?filter=all&per_page=100", paginate=True)
        checks = check_run_pages(pages)
        if checks is None:
            return False
        if (required or recorded_checks) and not review_checks(
                checks, required, head, number=number, recorded=recorded_checks):
            return False
        latest = {}
        for check in checks:
            key = (check["app"]["slug"], check["name"])
            if check["head_sha"] == head and (key not in latest or check["id"] > latest[key]["id"]):
                latest[key] = check
        if any(c["status"] != "completed" or c["conclusion"] != "success" for c in latest.values()):
            return False
        combined = self.gh(f"repos/{repo}/commits/{head}/status")
        return combined["total_count"] == 0 or combined["state"] == "success"

    def ensure_commit(self, git_dir, repo, base_ref, batch_id, sha):
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0"}
        has = subprocess.run(["git", f"--git-dir={git_dir}", "cat-file", "-e", f"{sha}^{{commit}}"],
                             env=env, capture_output=True, timeout=10, check=False)
        if has.returncode == 0:
            return True
        fetch_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        fetch_env.update(GIT_TERMINAL_PROMPT="0")
        subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
             "-c", "credential.helper=!gh auth git-credential", "-C", git_dir,
             "fetch", "--no-tags", "--quiet", f"https://github.com/{repo}.git",
             f"+refs/heads/{base_ref}:refs/autopilot-merge/{batch_id}/tip"],
            env=fetch_env, capture_output=True, timeout=60, check=False,
        )
        return subprocess.run(["git", f"--git-dir={git_dir}", "cat-file", "-e", f"{sha}^{{commit}}"],
                              env=env, capture_output=True, timeout=10, check=False).returncode == 0

    def can_cleanly_merge_on(self, git_dir, tip, head):
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0"}

        def git(*args, check=True):
            return subprocess.run(["git", f"--git-dir={git_dir}", "-c", "core.hooksPath=/dev/null", *args],
                                  env=env, capture_output=True, check=check, timeout=30)

        try:
            _, conflicts = merge_tree(git, tip, head)
            return not conflicts
        except (OSError, ValueError, subprocess.SubprocessError):
            return False

    def apply_batch(self, row, payload, parsed):
        batch_id = row["batch"]
        project_id = row["project"]
        project = self.policy["projects"][project_id]
        repo, base_ref = row["repository"], row["base_ref"]
        full_by_pr = {item["pr"]: item for item in payload["full_items"]}
        risk_by_pr = payload["risk_by_pr"]
        per_pr_preview = payload["coupling"]["per_pr"]

        with self.relay.db() as db:
            item_rows = {r["pr"]: dict(r) for r in db.execute(
                "SELECT * FROM merge_review_items WHERE batch=?", (batch_id,)
            ).fetchall()}

        if parsed["outcome"] == "awaiting_verification":
            fallback_route = "blocked" if self.direct_merge or self.pass_status == "done" else "manual_confirm"
            decisions = {
                pr: {"pr": pr, "head": item["head"], "route": fallback_route,
                     "conflicts_with": [], "reason": parsed["summary"]}
                for pr, item in full_by_pr.items()
            }
            ordered_prs = list(full_by_pr)
        else:
            decisions = {}
            for dec in parsed["decisions"]:
                pr = dec["pr"]
                effective = dict(dec)
                # Direct git conflicts with latest base always force rework.
                if (per_pr_preview.get(str(pr)) or per_pr_preview.get(pr, {})).get("direct_conflicts"):
                    effective["route"] = "rework"
                    effective["reason"] = "与最新目标分支存在直接 Git 冲突：" + effective["reason"]
                elif self.direct_merge and effective["route"] == "manual_confirm":
                    # No human acceptance column: compatible PRs merge directly to done.
                    effective["route"] = "auto_merge"
                elif not self.direct_merge and effective["route"] == "auto_merge" and (
                        risk_by_pr[str(pr)]["deterministic_high_risk"]
                        or not full_by_pr[pr].get("delivery_ready", True)):
                    effective["route"] = "manual_confirm"
                    effective["reason"] = "命中高风险/敏感路径或待核验门禁，转人工交付核验：" + effective["reason"]
                decisions[pr] = effective
            ordered_prs = [pr for pr in parsed["merge_order"] if decisions[pr]["route"] != "rework"]
            for pr, dec in decisions.items():
                if dec["route"] != "rework" and pr not in ordered_prs:
                    ordered_prs.append(pr)

        # 1. Return rework / coupled items to delivery_status first.
        for pr, dec in decisions.items():
            if dec["route"] != "rework" or item_rows[pr]["state"] != "pending":
                continue
            item = full_by_pr[pr]
            coupled = f"（关联前置 PR：{', '.join('#' + str(x) for x in dec['conflicts_with'])}）" if dec["conflicts_with"] else ""
            reason = dec["reason"] + coupled
            self.return_item_to_delivery(item["issue"], project, item["claim"], pr, repo, base_ref, item["head"], reason)
            with self.relay.db() as db:
                db.execute("UPDATE merge_review_items SET route='rework', state='rework', reason=? WHERE batch=? AND pr=?",
                           (reason, batch_id, pr))
            item_rows[pr]["state"] = "rework"

        # 2. Walk compatible items in merge_order, tracking verified sequential bases.
        allowed_bases = [payload["base"]]
        for pr in list(ordered_prs):
            saved = item_rows[pr]
            if saved["state"] == "merged" and saved.get("merge_sha"):
                allowed_bases.append(saved["merge_sha"])
                continue
            if saved["state"] != "pending":
                continue
            item = full_by_pr[pr]
            dec = decisions[pr]
            issue = self.native.cli("issue", "get", item["issue"])
            if (issue.get("status") != self.status
                    or review_evidence.source_hashes(issue) != item["issue_sources"]):
                with self.relay.db() as db:
                    db.execute("UPDATE merge_review_items SET state='skipped', reason='issue_changed' WHERE batch=? AND pr=?",
                               (batch_id, pr))
                continue

            if dec["route"] == "auto_merge":
                pr_obj = self.gh(f"repos/{repo}/pulls/{pr}")
                ref_tip = self.gh(f"repos/{repo}/git/ref/heads/{quote(base_ref, safe='/')}")["object"]["sha"]
                if ref_tip != payload["base"]:
                    self.ensure_commit(payload["git_dir"], repo, base_ref, batch_id, ref_tip)
                can_merge = (
                    pr_obj.get("state") == "open" and pr_obj.get("draft") is False
                    and pr_obj["head"]["sha"] == item["head"] and pr_obj["base"]["ref"] == base_ref
                    and pr_obj.get("mergeable") is not False
                    and ref_tip in allowed_bases
                    and (ref_tip == payload["base"] or self.can_cleanly_merge_on(payload["git_dir"], ref_tip, item["head"]))
                    and self.checks_ok(project, repo, pr, item["head"], item["checks"])
                )
                if not can_merge:
                    reason = "自动合并前目标分支或 PR/CI 状态变化，需重新核对基线"
                    self.return_item_to_delivery(item["issue"], project, item["claim"], pr,
                                                 repo, base_ref, item["head"], reason)
                    with self.relay.db() as db:
                        db.execute("UPDATE merge_review_items SET route='rework', state='rework', reason=? WHERE batch=? AND pr=?",
                                   (reason, batch_id, pr))
                    continue

                comment_key = f"merge-review:{batch_id}"
                spec_record = {
                    "repository": repo, "pr": pr, "base_ref": base_ref, "base": ref_tip,
                    "head": item["head"], "claim": item["claim"], "checks": item["checks"],
                    "issue_sources": item["issue_sources"],
                }
                with self.relay.db() as db:
                    db.execute("""INSERT OR IGNORE INTO approved_project_merges
                        VALUES (?, ?, ?, ?, ?, 'sent', NULL)""",
                               (item["claim"], comment_key, item["issue"], batch_id, json.dumps(spec_record)))
                    self.relay.fact(db, "approved_merge.sent", item["issue"], {"pr": pr, "comment": comment_key})
                outcome = self.merge(f"repos/{repo}/pulls/{pr}", item["head"])
                if outcome.get("merged") is False:
                    with self.relay.db() as db:
                        db.execute("UPDATE approved_project_merges SET state='rejected' WHERE claim=? AND comment=?",
                                   (item["claim"], comment_key))
                        db.execute("UPDATE merge_review_items SET route='rework', state='rework', reason='github_rejected' WHERE batch=? AND pr=?",
                                   (batch_id, pr))
                    self.return_item_to_delivery(item["issue"], project, item["claim"], pr,
                                                 repo, base_ref, item["head"], "GitHub 拒绝自动合并")
                    continue
                merged_pr = self.gh(f"repos/{repo}/pulls/{pr}")
                merge_sha = merged_pr.get("merge_commit_sha") or outcome.get("sha") or ""
                if not merged_pr.get("merged") or not SHA.fullmatch(merge_sha):
                    return  # Reconcile on next tick once GitHub reflects merge state.
                allowed_bases.append(merge_sha)
                latest_issue = self.native.cli("issue", "get", item["issue"])
                if latest_issue["status"] != "done":
                    self.native.api("PUT", self.issue_path(item["issue"]), {
                        "status": "done", "expected_revision": latest_issue["revision"], "suppress_run": True,
                    })
                with self.relay.db() as db:
                    db.execute("UPDATE approved_project_merges SET state='done', merge_sha=? WHERE claim=? AND comment=?",
                               (merge_sha, item["claim"], comment_key))
                    db.execute("""UPDATE merge_review_items SET route='auto_merge', state='merged',
                                  verified_bases=?, merge_sha=?, reason=? WHERE batch=? AND pr=?""",
                               (json.dumps(allowed_bases), merge_sha, dec["reason"], batch_id, pr))
                    self.relay.fact(db, "merge_review.auto_merged", item["issue"],
                                    {"batch": batch_id, "pr": pr, "merge_sha": merge_sha})
                self.post_comment(item["issue"],
                                  f"合流审查通过（已与同批 PR 联合校验无耦合），已按批次顺序自动 Squash 合并 PR #{pr}（{merge_sha[:12]}）并结单：{dec['reason']}",
                                  suppress=[self.reviewer, project["developer"]])
            elif dec["route"] == "blocked":
                change = {"status": "blocked", "expected_revision": issue["revision"], "suppress_run": True}
                if self.policy.get("owner"):
                    change.update(assignee_type="member", assignee_id=self.policy["owner"])
                self.native.api("PUT", self.issue_path(item["issue"]), change)
                with self.relay.db() as db:
                    db.execute("""UPDATE merge_review_items SET route='blocked', state='skipped',
                                  reason=? WHERE batch=? AND pr=?""",
                               (dec["reason"], batch_id, pr))
                    self.relay.fact(db, "merge_review.awaiting_verification", item["issue"],
                                    {"batch": batch_id, "pr": pr, "reason": dec["reason"]})
                self.post_comment(item["issue"],
                                  f"合流审查暂未完成校验，已暂停在阻塞列待核查：{dec['reason']}",
                                  suppress=[self.reviewer, project["developer"]])
            else:
                # manual_confirm (optional legacy mode when direct_merge=False)
                change = {"status": self.pass_status, "expected_revision": issue["revision"], "suppress_run": True}
                if self.policy.get("owner"):
                    change.update(assignee_type="member", assignee_id=self.policy["owner"])
                with self.relay.db() as db:
                    db.execute("""INSERT INTO approved_merge_risk VALUES (?, ?, 1)
                        ON CONFLICT(claim, head) DO UPDATE SET needs_owner=1""",
                               (item["claim"], item["head"]))
                self.native.api("PUT", self.issue_path(item["issue"]), change)
                with self.relay.db() as db:
                    db.execute("""UPDATE merge_review_items SET route='manual_confirm', state='manual_confirm',
                                  verified_bases=?, reason=? WHERE batch=? AND pr=?""",
                               (json.dumps(allowed_bases), dec["reason"], batch_id, pr))
                    self.relay.fact(db, "merge_review.manual_confirm", item["issue"],
                                    {"batch": batch_id, "pr": pr, "verified_bases": allowed_bases})
                self.post_comment(item["issue"],
                                  f"合流审查已完成（已与同批 PR 联合校验兼容，走人工核验分支）：{dec['reason']}。拖到「已完成」或评论「同意」即可合并。",
                                  suppress=[self.reviewer, project["developer"]])

        self.set_batch_state(batch_id, row["anchor_issue"], "complete")


def _is_uuid(value):
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError):
        return False
