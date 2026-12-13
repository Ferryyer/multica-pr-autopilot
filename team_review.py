"""Scoped review delivery lane for relay.py. GitHub is read-only; Multica schedules runs."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import quote
import uuid

from relay import encoded
import review_evidence
import pr_conflicts

SHA = re.compile(r"[0-9a-f]{40}")
READY = "in_progress"
REVIEW = "in_review"
ACTIVE = {"queued", "dispatched", "running", "waiting_local_directory"}
DELIVERY_RUN_KINDS = {"direct", "comment"}
IN_FLIGHT = ("intent", "running", "uncertain", "result_intent", "scope_stale")
OUTCOMES = {"pass", "rework", "owner", "awaiting_verification"}
# Controller-only outcome after the rework limit; reviewer receipts can never claim it.
HANDBACK = "handback"
REWORK_LIMIT = 2


def handed_back(row):
    """True for a review row that closed a cycle by handing the issue back to its pusher.

    Pre-upgrade controllers stored the same rework-limit stop as outcome ``owner``;
    those rows are recognized by the third valid rework shape (all blockers local).
    """
    if not row["result"]:
        return False
    result = json.loads(row["result"])
    if result.get("outcome") == HANDBACK:
        return True
    blockers = [f for f in result.get("findings") or [] if isinstance(f, dict) and f.get("blocking")]
    return (result.get("outcome") == "owner" and json.loads(row["claim"]).get("reworks", 0) >= REWORK_LIMIT
            and bool(blockers) and all(f.get("locally_fixable") is True for f in blockers))


def read_block(output, name):
    if not isinstance(output, str):
        raise ValueError("missing run output")
    blocks = re.findall(r"```" + name + r"\s*\n(.*?)\n```", output, re.S)
    if len(blocks) != 1 or len(blocks[0].encode()) > 32_000:
        raise ValueError("expected one bounded " + name + " receipt")
    result = json.loads(blocks[0])
    if not isinstance(result, dict):
        raise ValueError("receipt must be an object")
    return result


def output(run):
    return (run.get("result") or {}).get("output")


def developer_run_matches(run, issue, project):
    return (run.get("agent_id") == project["developer"] and run.get("issue_id") == issue["id"]
            and run.get("workspace_id") == issue["workspace_id"])


def review_result(value, claim):
    if any(value.get(k) != claim[k] for k in ("claim", "base", "head")):
        raise ValueError("receipt targets a different review")
    decision = value.get("outcome")
    if decision not in OUTCOMES or not _text(value.get("summary")):
        raise ValueError("invalid review outcome or summary")
    findings = value.get("findings")
    resolved = value.get("resolved")
    if not isinstance(findings, list) or not isinstance(resolved, list):
        raise ValueError("missing findings or resolutions")
    ids = set()
    for f in findings:
        if (not isinstance(f, dict)
                or not all(_text(f.get(k)) for k in ("id", "path", "trigger", "actual", "expected", "evidence"))
                or type(f.get("line")) is not int or f["line"] < 1
                or f.get("severity") not in ("P0", "P1", "P2", "P3")
                or type(f.get("blocking")) is not bool or type(f.get("locally_fixable")) is not bool
                or f["id"] in ids):
            raise ValueError("invalid or duplicate finding")
        ids.add(f["id"])
    fixed = set()
    for f in resolved:
        if not isinstance(f, dict) or not _text(f.get("id")) or not _text(f.get("evidence")) or f["id"] in ids | fixed:
            raise ValueError("invalid or contradictory resolution")
        fixed.add(f["id"])
    blockers = {f["id"] for f in findings if f["blocking"]}
    old = {f["id"] for f in claim["previous"] if f["blocking"]}
    if (decision == "pass" and blockers
            or decision in ("pass", "rework") and not old <= fixed | blockers
            or decision == "rework" and (not blockers or any(
                f["blocking"] and not f["locally_fixable"] for f in findings))):
        raise ValueError("unresolved or nonlocal blocking finding")
    if "evidence_contract" in claim:
        review_evidence.validate(value, claim)
    return value


def _text(x):
    return isinstance(x, str) and 0 < len(x.strip()) <= 2000


def _positive_id(value):
    return type(value) is int and value > 0


def _check_row(row):
    return (isinstance(row, dict) and _positive_id(row.get("id"))
            and isinstance(row.get("app"), dict) and _text(row["app"].get("slug"))
            and _text(row.get("name")) and _text(row.get("head_sha"))
            and _text(row.get("status")) and "conclusion" in row)


def check_run_pages(pages):
    """Validate the complete gh --paginate --slurp result for 100 checks per page."""
    if not isinstance(pages, list) or not pages or not isinstance(pages[0], dict):
        return None
    count = pages[0].get("total_count")
    if type(count) is not int or count < 0 or len(pages) != max(1, (count + 99) // 100):
        return None
    checks = []
    seen = set()
    for page in pages:
        if (not isinstance(page, dict) or type(page.get("total_count")) is not int
                or page["total_count"] != count):
            return None
        rows = page.get("check_runs")
        if not isinstance(rows, list) or len(rows) != min(100, count - len(checks)):
            return None
        for row in rows:
            if not _check_row(row) or row["id"] in seen:
                return None
            seen.add(row["id"])
            checks.append(row)
    return checks


def review_checks(runs, required, head, *, number, recorded=None):
    """Check current results and, at merge time, revalidate the evidence in the claim."""
    if not _positive_id(number):
        return False
    latest = {}
    by_id = {}
    seen = set()
    for check in runs:
        if not _check_row(check) or check["id"] in seen:
            return False
        seen.add(check["id"])
        if check["head_sha"] != head:
            continue
        by_id[check["id"]] = check
        key = (check["app"]["slug"], check["name"])
        if key not in latest or check["id"] > latest[key]["id"]:
            latest[key] = check
    expected = {(entry["app"], entry["name"]) for entry in required}

    def passed(item):
        if item is None or item["status"] != "completed" or item["conclusion"] != "success":
            return False
        if item["app"]["slug"] != "github-actions":
            return True
        links = item.get("pull_requests")
        if not isinstance(links, list) or len(links) != 1 or not isinstance(links[0], dict):
            return False
        link = links[0]
        return (_positive_id(link.get("number")) and link["number"] == number
                and isinstance(link.get("head"), dict) and link["head"].get("sha") == head)

    if not expected or not all(passed(latest.get(key)) for key in expected):
        return False
    if recorded is None:
        return True
    # Older claims store only the check ID. Resolve those IDs from the same live response.
    witnessed = set()
    for proof in recorded:
        if not isinstance(proof, dict) or not _positive_id(proof.get("id")):
            return False
        check = by_id.get(proof["id"])
        if not passed(check) or any(proof[k] != check.get(k) for k in
                                    ("head_sha", "name", "conclusion", "details_url") if k in proof):
            return False
        witnessed.add((check["app"]["slug"], check["name"]))
    return witnessed == expected and len(recorded) == len(expected)


def run_matches_pr(run, pr):
    links = run.get("pull_requests")
    if not isinstance(links, list) or len(links) != 1 or not isinstance(links[0], dict):
        return False
    link = links[0]
    return (_positive_id(link.get("number")) and link["number"] == pr["number"]
            and isinstance(link.get("head"), dict) and isinstance(link.get("base"), dict)
            and link["head"].get("sha") == pr["head"]["sha"]
            and link["base"].get("ref") == pr["base"]["ref"]
            and link["base"].get("sha") == pr["base"]["sha"])


class GitHubRead:
    def __call__(self, route, paginate=False):
        args = ["gh", "api", "--method", "GET", route]
        if paginate:
            args += ["--paginate", "--slurp"]
        for attempt in range(3):
            try:
                return json.loads(subprocess.check_output(args, text=True, timeout=45,
                                                          stderr=subprocess.PIPE))
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
                details = error.stderr or ""
                if isinstance(details, bytes):
                    details = details.decode(errors="replace")
                transient = isinstance(error, subprocess.TimeoutExpired) or re.search(
                    r"TLS handshake timeout|i/o timeout|connection reset|connection timed out|"
                    r"context deadline exceeded|Client.Timeout exceeded", details, re.I)
                if attempt == 2 or not transient:
                    raise
                time.sleep(0.5 * (2 ** attempt))


def materialize(path, claim, branch):
    """Fetch only Git objects. The sandbox opens the private mirror without network."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", claim["repo"]):
        raise ValueError("invalid repository binding")
    path = Path(path).resolve() / (claim["repo"].replace("/", "--") + ".git")
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
             "-c", "credential.helper=!gh auth git-credential", *args],
            text=True, timeout=120, env=env, stderr=subprocess.DEVNULL,
        ).strip()

    if not path.exists():
        git("init", "--bare", str(path))
        path.chmod(0o700)
    if os.path.islink(path) or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise ValueError("untrusted review mirror")
    repo_url = "https://github.com/" + claim["repo"] + ".git"
    claim_ref = "refs/autopilot-review/" + claim["claim"]
    base_ref = claim.get("base_ref", branch)
    git("check-ref-format", f"refs/heads/{base_ref}")
    fetches = [f"+refs/heads/{base_ref}:{claim_ref}/base",
               f"+refs/pull/{claim['pr']}/head:{claim_ref}/head"]
    objects = ["base", "head"]
    if "policy" in claim:
        fetches.append(f"+{claim['policy']}:{claim_ref}/policy")
        objects.append("policy")
    git("-C", str(path), "fetch", "--no-tags", repo_url,
        *fetches)
    for key in objects:
        if git("-C", str(path), "rev-parse", f"{claim_ref}/{key}") != claim[key]:
            raise ValueError("fetched PR changed")
    return str(path)


PRIVATE_KEY_RE = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
    rb"|---- BEGIN SSH2 ENCRYPTED PRIVATE KEY ----"
)
DEFAULT_RESTRICTED_PARTS = {"restricted-assets", "restricted_assets"}
MAX_BLOB_BYTES = 10 * 1024 * 1024


def local_baseline_errors(git_dir, base, head, restricted_parts=None):
    """Fast local bare-repo replacement for the cloud baseline PR check."""
    restricted = DEFAULT_RESTRICTED_PARTS if restricted_parts is None else {
        part.casefold() for part in restricted_parts
    }
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0"}

    def git(*args, check=True):
        return subprocess.run(
            ["git", f"--git-dir={git_dir}", "-c", "core.hooksPath=/dev/null", *args],
            env=env, capture_output=True, check=check, timeout=30,
        )

    failures = []
    if git("diff", "--check", f"{base}...{head}", check=False).returncode != 0:
        failures.append("whitespace_or_conflict_marker")
    changed = git("diff", "--no-renames", "--diff-filter=ACMT", "--name-only", "-z",
                  f"{base}...{head}").stdout.split(b"\0")
    for raw in changed:
        if not raw:
            continue
        path = os.fsdecode(raw)
        if restricted.intersection(part.casefold() for part in path.split("/")):
            failures.append(f"restricted_path:{path}")
            continue
        entry = git("ls-tree", "-z", head, "--", ":(literal)" + path).stdout
        meta = entry.split(b"\t", 1)[0].split()
        if len(meta) != 3 or meta[1] != b"blob":
            failures.append(f"unsupported_object:{path}")
            continue
        oid = meta[2].decode("ascii")
        if int(git("cat-file", "-s", oid).stdout) > MAX_BLOB_BYTES:
            failures.append(f"oversized_blob:{path}")
            continue
        blob = git("cat-file", "blob", oid).stdout
        if PRIVATE_KEY_RE.search(blob):
            failures.append(f"private_key:{path}")
        elif blob.startswith(b"version https://git-lfs.github.com/spec/v1\n"):
            size = re.search(rb"(?m)^size (\d+)$", blob)
            if size and int(size[1]) > MAX_BLOB_BYTES:
                failures.append(f"oversized_lfs:{path}")
    return failures


class TeamReview:
    def __init__(self, relay, github=None, materializer=materialize):
        self.relay = relay
        self.native = relay.native
        self.policy = relay.config["team_review"]
        self.delivery_status = self.policy.get("delivery_status", READY)
        self.gh = github or GitHubRead()
        self.materializer = materializer
        schema = """CREATE TABLE IF NOT EXISTS team_review (
            repository TEXT, pr INTEGER, base_ref TEXT, base TEXT, head TEXT, issue TEXT,
            state TEXT, claim TEXT, run TEXT, result TEXT,
            UNIQUE(claim)
        )"""
        with relay.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS team_review_checks (
                repository TEXT, pr INTEGER, head TEXT, checks TEXT NOT NULL,
                PRIMARY KEY(repository,pr,head)
            )""")
            db.execute(schema)
            columns = list(db.execute("PRAGMA table_info(team_review)"))
            if any(column["pk"] for column in columns):
                # Append claims for a new original source on the same PR/head.
                # Preserve insertion order, run IDs, results and the exact old handoff.
                db.execute("ALTER TABLE team_review RENAME TO team_review_legacy")
                db.execute(schema)
                for row in db.execute("SELECT * FROM team_review_legacy ORDER BY rowid").fetchall():
                    claim = json.loads(row["claim"])
                    project = self.policy["projects"].get(claim.get("project"), {})
                    base_ref = row["base_ref"] if "base_ref" in row.keys() else project.get("branch", "main")
                    db.execute("INSERT INTO team_review VALUES (?,?,?,?,?,?,?,?,?,?)",
                               (row["repository"], row["pr"], base_ref,
                                claim["base"], row["head"], row["issue"], row["state"], row["claim"],
                                row["run"], row["result"]))
                db.execute("DROP TABLE team_review_legacy")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS team_review_identity ON team_review(json_extract(claim, '$.claim'))")

    @property
    def merge_review_config(self):
        return self.policy.get("merge_review") or {}

    @property
    def pass_target(self):
        return self.merge_review_config.get("status") or self.policy["pass_status"]

    def issue_path(self, issue):
        return "/api/issues/" + str(uuid.UUID(issue))

    def snapshot(self, project, number, issue_key):
        repo = project["repository"]
        prefix = f"repos/{repo}"
        try:
            pr = self.gh(f"{prefix}/pulls/{number}")
        except subprocess.CalledProcessError as error:
            if isinstance(error.stderr, str) and re.search(r"^gh: .* \(HTTP 404\)$", error.stderr, re.M):
                return None
            raise
        head, base = pr["head"]["sha"], pr["base"]["sha"]
        base_ref = pr["base"]["ref"]
        all_bases = project.get("review_all_bases", False)
        if (pr.get("number") != number or pr.get("state") != "open" or pr.get("draft") is not False
                or not base_ref or (not all_bases and base_ref != project["branch"])
                or pr["base"]["repo"]["full_name"] != repo
                or (pr["head"].get("repo") or {}).get("full_name") != repo
                or not SHA.fullmatch(head) or not SHA.fullmatch(base)
                or not re.search(r"(?im)^\s*(?:closes|fixes|resolves)\s+" + re.escape(issue_key) + r"\s*[.!]?\s*$",
                                 pr.get("body") or "")):
            return None
        local_only = bool(project.get("local_baseline_check")) and not project.get("checks")
        if local_only:
            checks, evidence = [], []
        else:
            pages = self.gh(f"{prefix}/commits/{head}/check-runs?filter=all&per_page=100", paginate=True)
            checks = check_run_pages(pages)
            if checks is None:
                return None
            expected = {(x["app"], x["name"]) for x in project["checks"]}
            evidence = sorted(
                ({k: item.get(k) for k in ("id", "name", "status", "conclusion", "completed_at")}
                 for item in checks if item["head_sha"] == head and (item["app"]["slug"], item["name"]) in expected),
                key=lambda item: item["id"],
            )
        with self.relay.db() as db:
            db.execute("""INSERT INTO team_review_checks VALUES (?,?,?,?)
                          ON CONFLICT(repository,pr,head) DO UPDATE SET checks=excluded.checks
                          WHERE checks <> excluded.checks""", (repo,number,head,encoded(evidence)))
        policy_commit = base
        if all_bases:
            policy_ref = quote(project["branch"], safe="/")
            policy_commit = self.gh(f"{prefix}/git/ref/heads/{policy_ref}")["object"]["sha"]
            if not SHA.fullmatch(policy_commit):
                raise ValueError("invalid review policy revision")
        proof = [] if local_only else self.trusted_checks(project, checks, pr, policy_commit)
        if proof is None and not all_bases:
            return None
        readme_only = False
        if project.get("readme_only_docs") and pr.get("changed_files") == 1:
            comparison = self.gh(f"{prefix}/compare/{base}...{head}")
            files = [(f["filename"], f["status"]) for f in comparison.get("files", [])]
            readme_only = files == [("README.md", "modified")]
            if readme_only and not proof:
                return None
        rule = self.gh(f"{prefix}/contents/REVIEW.md?ref={policy_commit}")
        rules = base64.b64decode(rule["content"])
        if rule["type"] != "file" or not rules.strip() or len(rules) > 24_000:
            return None
        claim = {"repo": repo, "pr": number, "base_ref": base_ref, "base": base, "head": head,
                 "head_ref": pr["head"].get("ref"), "mergeable": pr.get("mergeable"),
                 "policy_sha256": hashlib.sha256(rules).hexdigest(), "checks": proof or []}
        protocol = project.get("evidence_protocol")
        targets = protocol.get("targets") if isinstance(protocol, dict) else None
        if isinstance(targets, list) and any(isinstance(t, dict) and "paths" in t for t in targets):
            pages = self.gh(f"{prefix}/pulls/{number}/files?per_page=100", paginate=True)
            files = [item for page in pages for item in page]
            filenames = {f["filename"] for f in files
                         if isinstance(f, dict) and isinstance(f.get("filename"), str) and f["filename"]}
            if type(pr.get("changed_files")) is int and len(filenames) == pr["changed_files"]:
                claim["changed_paths"] = sorted({
                    p for f in files if isinstance(f, dict)
                    for p in (f.get("filename"), f.get("previous_filename"))
                    if isinstance(p, str) and p
                })
        if readme_only:
            claim["readme_only"] = True
        if project.get("check_older_prs"):
            claim["pr_created_at"] = pr.get("created_at")
        if all_bases:
            status_label = "local_baseline" if local_only else ("verified" if proof else "unverified")
            claim.update(policy=policy_commit, ci_status=status_label)
        elif local_only:
            claim["ci_status"] = "local_baseline"
        return claim

    def trusted_checks(self, project, checks, pr, policy_commit):
        head = pr["head"]["sha"]
        if not review_checks(checks, project["checks"], head, number=pr["number"]):
            return None
        repo = project["repository"]
        prefix = f"repos/{repo}"
        proof = []
        runs = {}
        verified_paths = {}
        for entry in project["checks"]:
            matching = [c for c in checks if c["head_sha"] == head and c["app"]["slug"] == entry["app"]
                        and c["name"] == entry["name"]]
            latest = max(matching, key=lambda c: c["id"])
            proof.append({k: latest[k] for k in ("id", "name", "head_sha", "conclusion", "details_url")})
            if entry["app"] != "github-actions":
                continue
            path = entry["workflow"]
            if not re.fullmatch(r"\.github/workflows/[a-zA-Z0-9_.-]+\.ya?ml", path):
                raise ValueError("invalid trusted workflow path")
            details = re.fullmatch(r"https://github\.com/" + re.escape(repo)
                                   + r"/actions/runs/(\d+)/job/(\d+)", latest.get("details_url") or "")
            if not details:
                return None
            run_id, job_id = map(int, details.groups())
            if path in verified_paths and verified_paths[path] != run_id:
                return None
            if run_id not in runs:
                runs[run_id] = self.gh(f"{prefix}/actions/runs/{run_id}")
            run = runs[run_id]
            if (not _positive_id(run.get("id")) or run["id"] != run_id
                    or run["head_sha"] != head or run["path"].split("@")[0] != path
                    or run["event"] != "pull_request" or run.get("status") != "completed"
                    or run["conclusion"] != "success" or not run_matches_pr(run, pr)):
                return None
            job = self.gh(f"{prefix}/actions/jobs/{job_id}")
            if (not _positive_id(job.get("id")) or job["id"] != job_id
                    or not _positive_id(job.get("run_id")) or job["run_id"] != run_id
                    or not _positive_id(run.get("run_attempt")) or not _positive_id(job.get("run_attempt"))
                    or job["run_attempt"] != run["run_attempt"]
                    or job.get("head_sha") != head or job.get("name") != entry["name"]
                    or job.get("status") != "completed" or job.get("conclusion") != "success"
                    or job.get("check_run_url") != f"https://api.github.com/{prefix}/check-runs/{latest['id']}"):
                return None
            if path in verified_paths:
                continue
            # A PR that modifies how the required check works cannot approve itself.
            try:
                trusted = self.gh(f"{prefix}/contents/{path}?ref={policy_commit}")
                candidate = self.gh(f"{prefix}/contents/{path}?ref={head}")
            except subprocess.CalledProcessError:
                if project.get("review_all_bases"):
                    return None
                raise
            if trusted["type"] != "file" or not trusted["sha"] or trusted["sha"] != candidate["sha"]:
                return None
            verified_paths[path] = run_id
        return proof

    def review_context(self, issue, claim):
        """Pin the task discussion for the network-isolated reviewer."""
        comments = self.native.cli("issue", "comment", "list", issue["id"])
        if any(comment["issue_id"] != issue["id"] for comment in comments):
            raise ValueError("discussion belongs to a different issue")
        context = {
            "claim": claim["claim"],
            "issue": {k: issue[k] for k in ("id", "identifier", "title", "description", "revision")},
            "comments": [{k: comment[k] for k in ("author_type", "content", "id")} for comment in comments],
            "checks": claim["checks"],
            "ci_status": claim.get("ci_status", "verified"),
        }
        if "pr_created_at" in claim:
            context["older_open_pr_review"] = pr_conflicts.review_context(self.gh, claim)
        if "evidence_contract" in claim:
            review_evidence.context_matches(context, claim)
        data = encoded(context).encode()
        directory = Path(self.policy["mirror_root"]).resolve() / "review-context"
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        # Competing preparation attempts must not overwrite the context used by
        # the winner, even when discussion/revision changes between their reads.
        checksum = hashlib.sha256(data).hexdigest()
        target = directory / (claim["claim"] + "-" + checksum + ".json")
        with NamedTemporaryFile(dir=directory, delete=False) as staged:
            try:
                staged.write(data)
                staged.close()
                Path(staged.name).replace(target)
            finally:
                Path(staged.name).unlink(missing_ok=True)
        return {"context_file": str(target), "context_sha256": hashlib.sha256(data).hexdigest()}

    def still_current(self, claim):
        pr = self.gh(f"repos/{claim['repo']}/pulls/{claim['pr']}")
        return (pr.get("state") == "open" and pr.get("draft") is False
                and pr["base"]["ref"] == claim.get("base_ref", pr["base"]["ref"])
                and pr["base"]["sha"] == claim["base"] and pr["head"]["sha"] == claim["head"])

    def project_binding(self, project_id, project):
        effective = self.native.cli("project", "workflow", "get", project_id)["workflow"]
        steps = {step["status_key"]: step for step in effective["steps"]}
        review = steps.get(REVIEW, {})
        acceptance = steps.get(self.policy["pass_status"], {})
        human_handlers = [{"type": "none"}]
        if self.policy.get("owner"):
            human_handlers.append({"type": "member", "id": self.policy["owner"]})
        resources = self.native.cli("project", "resource", "list", project_id)
        repos = [resource["resource_ref"] for resource in resources
                 if resource["resource_type"] == "github_repo"]
        merge_step_ok = (not self.merge_review_config
                         or steps.get(self.pass_target, {}).get("handler") == {"type": "none"})
        return (effective["id"] == self.policy["workflow"]
                and (not project.get("recover_missing_handoff") or steps.get(self.delivery_status, {}).get("handler")
                     == {"type": "agent", "id": project["developer"]})
                and review.get("handler") == {"type": "agent", "id": self.policy["reviewer"]}
                and review.get("next_status_key") == self.pass_target
                and merge_step_ok
                and acceptance.get("handler") in human_handlers
                and len(repos) == 1 and repos[0].get("url") == "https://github.com/" + project["repository"]
                and repos[0].get("ref") == project["branch"])

    def missing_delivery_receipt(self, issue, developer_run, reason):
        """Record bounded diagnostics once per scoped native run, including on restart."""
        run_id = developer_run.get("id")
        if not isinstance(run_id, str) or not run_id:
            return
        kind = "team_review.delivery_receipt_missing"
        with self.relay.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("""SELECT 1 FROM facts WHERE kind=? AND job=?
                                 AND json_extract(data, '$.run_id')=? LIMIT 1""",
                              (kind, issue["id"], run_id)).fetchone():
                self.relay.fact(db, kind, issue["id"], {"run_id": run_id, "reason": reason})

    def delivery_project(self, issue):
        project = self.policy["projects"].get(issue.get("project_id"))
        if (project and issue.get("workspace_id") == self.relay.config["workspace_id"]
                and issue["status"] == self.delivery_status and issue.get("assignee_type") == "agent"
                and issue.get("assignee_id") == project["developer"]):
            return project

    def delivery_snapshot(self, issue, project, developer_run):
        """Return the ready snapshot or a receipt defect. Neither means waiting on GitHub."""
        try:
            delivery = read_block(output(developer_run), "pr-delivery")
        except (ValueError, TypeError):
            return None, "missing_or_malformed_block"
        number = delivery.get("pr")
        if (delivery.get("issue") != issue["id"] or delivery.get("repository") != project["repository"]
                or delivery.get("ready") is not True or type(number) is not int or number < 1
                or not isinstance(delivery.get("head"), str) or not SHA.fullmatch(delivery["head"])
                or issue.get("parent_issue_id") and delivery.get("standalone") is not True):
            return None, "invalid_delivery_fields"
        branch_keys = ("base_ref", "head_ref")
        require_branches = project.get("require_branch_receipt", self.policy.get("require_branch_receipt", False))
        if require_branches and any(not _text(delivery.get(key)) for key in branch_keys):
            return None, "missing_branch_refs"
        # Match the native developer receipt and the GitHub PR's explicit issue link.
        snap = self.snapshot(project, number, issue["identifier"])
        if not snap or snap["head"] != delivery["head"]:
            return None, None
        if any(delivery[key] != snap[key] for key in branch_keys if key in delivery):
            return None, "branch_refs_mismatch"
        return snap, None

    def current_delivery(self, issue, project, runs):
        """Find the latest usable receipt, keeping any diagnostic for the newest run."""
        if any(run.get("status") in ACTIVE and developer_run_matches(run, issue, project) for run in runs):
            return None, None, None
        with self.relay.db() as db:
            # Preparations and stale snapshots leave the existing delivery cycle open.
            boundary = db.execute("""SELECT json_extract(claim, '$.prior_runs') FROM team_review
                                     WHERE issue=? AND state NOT IN ('preparing', 'stale')
                                     AND json_type(claim, '$.prior_runs')='array'
                                     ORDER BY rowid DESC LIMIT 1""", (issue["id"],)).fetchone()
        prior_runs = set(json.loads(boundary[0])) if boundary else set()
        latest_failure = (None, None, None)
        for run in runs:
            if run["id"] in prior_runs:
                break
            if (run.get("status") != "completed" or run.get("kind") not in DELIVERY_RUN_KINDS
                    or not developer_run_matches(run, issue, project)):
                continue
            snap, defect = self.delivery_snapshot(issue, project, run)
            if defect is None:
                return run, snap, None
            if latest_failure[0] is None:
                latest_failure = run, None, defect
        return latest_failure

    def consider(self, issue, developer_run):
        project = self.delivery_project(issue)
        if (not project or developer_run.get("status") != "completed"
                or developer_run.get("kind") not in DELIVERY_RUN_KINDS
                or not developer_run_matches(developer_run, issue, project)):
            return "ignored"
        snap, defect = self.delivery_snapshot(issue, project, developer_run)
        if defect:
            self.missing_delivery_receipt(issue, developer_run, defect)
            return "waiting" if defect == "branch_refs_mismatch" else "ignored"
        if snap is None:
            return "waiting"
        return self.dispatch_delivery(issue, project, snap, developer_run)

    def prepare_review(self, issue, project, snap, run_id, *, check_only=False):
        """Apply the persisted claim gates. Recovery can check eligibility without reserving a claim."""
        number = snap["pr"]
        changed_paths = snap.pop("changed_paths", None)
        previous, iterations = [], 0
        with self.relay.db() as db:
            db.execute("BEGIN" if check_only else "BEGIN IMMEDIATE")
            rows = db.execute("SELECT * FROM team_review WHERE repository=? AND pr=? ORDER BY rowid",
                              (snap["repo"], number)).fetchall()
            same_target = [r for r in rows if r["base_ref"] == snap["base_ref"]]
            if any(r["issue"] != issue["id"] for r in rows):
                return "already_claimed", None
            if any(r["result"] and json.loads(r["result"])["outcome"] == "owner" and not handed_back(r)
                   for r in same_target):
                return "owner_required", None
            # A rework-limit handback closes one review cycle. Only a delivery run that
            # started after that handback may open the next cycle, which counts afresh.
            start = max((i + 1 for i, r in enumerate(same_target) if handed_back(r)), default=0)
            if start and run_id in json.loads(same_target[start - 1]["claim"]).get("prior_runs", []):
                return "waiting_for_new_delivery", None
            cycle = same_target[start:]
            bounced_claims = {
                row[0] for row in db.execute(
                    """SELECT json_extract(data, '$.claim') FROM facts
                       WHERE job=? AND kind IN ('approved_merge.drag_return_requested',
                                                'approved_merge.drag_returned_to_delivery',
                                                'merge_review.returned_to_delivery')""",
                    (issue["id"],),
                ).fetchall() if row[0]
            }
            # A review that reached no verdict (awaiting_verification) or whose later
            # drag-merge failed and was returned to delivery may be retried on the same
            # head/base, but only by a delivery run that started after that review.
            exact = [r for r in cycle if r["head"] == snap["head"] and r["base"] == snap["base"]
                     and not (r["result"] and run_id
                              and run_id not in json.loads(r["claim"]).get("prior_runs", [])
                              and (json.loads(r["result"])["outcome"] == "awaiting_verification"
                                   or (json.loads(r["result"])["outcome"] == "pass"
                                       and json.loads(r["claim"]).get("claim") in bounced_claims)))]
            if check_only and exact:
                return "already_claimed", None
            cached = next((r for r in exact if review_evidence.source_matches(
                issue, json.loads(r["claim"]), preparing=r["state"] == "preparing")), None)
            if cached and cached["state"] != "preparing":
                return "already_claimed", None
            if any(r["state"] in IN_FLIGHT for r in rows):
                return "waiting_for_previous", None
            if check_only:
                return "ready", None
            # Invalidate one unfinished preparation before considering another source.
            # A previously reviewed source is never redispatched (even A -> B -> A).
            for row in exact:
                if row["state"] == "preparing" and not review_evidence.source_matches(
                        issue, json.loads(row["claim"]), preparing=True):
                    db.execute("UPDATE team_review SET state='stale' WHERE claim=?", (row["claim"],))
                    self.relay.fact(db, "team_review.stale", issue["id"], {"claim": json.loads(row["claim"])["claim"]})
                    return "stale", None
            for index, row in enumerate(same_target):
                if row["result"]:
                    prior = json.loads(row["result"])
                    if prior["outcome"] == "rework" and index >= start:
                        iterations += 1
                    # Open blockers carry across cycles so the next reviewer must resolve them.
                    # A review without a verdict resolves nothing; it cannot drop old blockers.
                    if prior["outcome"] != "awaiting_verification" or prior["findings"]:
                        previous = prior["findings"]
            if cached:
                claim = json.loads(cached["claim"])
                claim.update(snap)
            else:
                claim = {**snap, "claim": str(uuid.uuid4()), "issue": issue["id"],
                         "previous": previous, "reworks": iterations, "project": issue["project_id"]}
                claim.update(review_evidence.new_contract(
                    project, issue, readme_only=snap.get("readme_only", False), changed_paths=changed_paths))
                if "evidence_contract" not in claim:
                    claim["issue_sources"] = review_evidence.source_hashes(issue)
                db.execute("INSERT INTO team_review VALUES(?,?,?,?,?,?,?,?,NULL,NULL)",
                           (snap["repo"], number, snap["base_ref"], snap["base"], snap["head"],
                            issue["id"], "preparing", encoded(claim)))
                self.relay.fact(db, "team_review.claimed", issue["id"], claim)
        return "ready", claim

    def dispatch_delivery(self, issue, project, snap, developer_run):
        if not self.project_binding(issue["project_id"], project):
            return "waiting_for_project_binding"
        status, claim = self.prepare_review(issue, project, snap, developer_run.get("id"))
        if claim is None:
            return status
        claim["git_dir"] = self.materializer(self.policy["mirror_root"], claim, project["branch"])
        if project.get("local_baseline_check"):
            restricted = project.get("restricted_paths")
            if restricted is None:
                restricted = self.policy.get("restricted_paths")
            baseline_errors = local_baseline_errors(
                claim["git_dir"], claim["base"], claim["head"], restricted_parts=restricted
            )
            if baseline_errors:
                self.set_state(claim, "stale")
                with self.relay.db() as db:
                    self.relay.fact(db, "team_review.local_baseline_rejected", issue["id"],
                                    {"claim": claim["claim"], "head": claim["head"], "errors": baseline_errors[:10]})
                return "baseline_rejected"
        # The controller never assigns, schedules, or starts a model directly.
        if not self.still_current(claim):
            self.set_state(claim, "stale")
            return "stale"
        if not self.project_binding(issue["project_id"], project):
            return "waiting_for_project_binding"
        current = self.native.cli("issue", "get", issue["id"])
        if not review_evidence.source_matches(current, claim, preparing=True):
            self.set_state(claim, "stale", expected="preparing")
            return "stale"
        if (current.get("project_id") != claim["project"] or current["status"] != self.delivery_status
                or current.get("assignee_type") != "agent" or current.get("assignee_id") != project["developer"]):
            return "waiting_for_issue_revision"
        if "evidence_contract" not in claim and "issue_sources" not in claim:
            claim["issue_sources"] = review_evidence.source_hashes(current)
        claim.update(self.review_context(current, claim))
        runs = self.native.cli("issue", "runs", issue["id"])
        if any(run.get("status") in ACTIVE and developer_run_matches(run, issue, project) for run in runs):
            return "waiting_for_developer"
        claim["prior_runs"] = [run["id"] for run in runs]
        if not self.set_state(claim, "intent", expected="preparing"):
            return "waiting_for_previous"
        if not self.still_current(claim):
            self.set_state(claim, "stale")
            return "stale"
        try:
            self.native.api("PUT", self.issue_path(issue["id"]), {
                "status": REVIEW, "expected_revision": current["revision"], "handoff_note": encoded(claim),
            })
        except HTTPError as error:
            # An explicit CAS rejection has no side effects; unknown responses keep
            # intent and must reconcile the matching run before another dispatch.
            if error.code in (409, 412):
                self.set_state(claim, "preparing", expected="intent")
            raise
        return "handed_off"

    def set_state(self, claim, state, run=None, result=None, expected=None):
        with self.relay.db() as db:
            cursor = db.execute("""UPDATE team_review SET state=?,claim=?,run=coalesce(?,run),result=coalesce(?,result)
                        WHERE json_extract(claim, '$.claim')=? AND (? IS NULL OR state=?)""",
                       (state, encoded(claim), run, encoded(result) if result else None,
                        claim["claim"], expected, expected))
            if not cursor.rowcount:
                return False
            self.relay.fact(db, "team_review." + state, claim["issue"],
                            {"claim": claim["claim"], "run": run, "outcome": result and result["outcome"]})
            return True

    def retire_scope(self, issue, claim):
        """Drain the old run, retain evidence, and return delivery without waking it.

        Persist before the CAS write so a conflict or lost response can be reconciled
        on restart. The existing developer receipt can claim a new source once only.
        """
        self.set_state(claim, "scope_stale")
        if issue["status"] == REVIEW:
            runs = self.native.cli("issue", "runs", claim["issue"])
            with self.relay.db() as db:
                row = db.execute("SELECT run FROM team_review WHERE json_extract(claim, '$.claim')=?",
                                 (claim["claim"],)).fetchone()
            if (issue.get("assignee_type") != "agent" or issue.get("assignee_id") != self.policy["reviewer"]
                    or not runs or runs[0]["id"] != row["run"]):
                self.set_state(claim, "uncertain")
                return
            project = self.policy["projects"][claim["project"]]
            self.native.api("PUT", self.issue_path(issue["id"]), {
                "status": self.delivery_status, "expected_revision": issue["revision"], "suppress_run": True,
                "assignee_type": "agent", "assignee_id": project["developer"],
            })
        self.set_state(claim, "stale")

    def reconcile(self, row):
        claim = json.loads(row["claim"])
        issue = self.native.cli("issue", "get", claim["issue"])
        if issue.get("project_id") != claim.get("project"):
            if row["state"] != "uncertain":
                self.set_state(claim, "uncertain")
            return
        if row["state"] == "scope_stale":
            self.retire_scope(issue, claim)
            return
        if row["state"] == "result_intent":
            if not review_evidence.source_matches(issue, claim):
                self.retire_scope(issue, claim)
                return
            if issue["status"] == claim["target"]:
                self.set_state(claim, "complete")
            elif (issue["status"] == REVIEW and issue.get("assignee_type") == "agent"
                  and issue.get("assignee_id") == self.policy["reviewer"]):
                runs = self.native.cli("issue", "runs", claim["issue"])
                if runs and runs[0]["id"] == row["run"]:
                    self.apply_result(issue, claim, json.loads(row["result"]))
            return
        runs = self.native.cli("issue", "runs", claim["issue"])
        matches = [run for run in runs if run.get("agent_id") == self.policy["reviewer"]
                   and run.get("handoff_note") == encoded({k: v for k,v in claim.items() if k != "target"})
                   and run["id"] not in claim.get("prior_runs", [])]
        if row["run"]:
            matches = [run for run in matches if run["id"] == row["run"]]
        if len(matches) != 1 or "prior_runs" not in claim:
            self.set_state(claim, "uncertain")
            return
        run = matches[0]
        if run["status"] in ACTIVE:
            if row["state"] != "running":
                self.set_state(claim, "running", run["id"])
            return
        if not self.still_current(claim):
            self.set_state(claim, "stale", run["id"])
            if issue["status"] == REVIEW:
                developer = self.policy["projects"][issue["project_id"]]["developer"]
                self.native.api("PUT", self.issue_path(issue["id"]), {
                    "status": self.delivery_status, "expected_revision": issue["revision"], "suppress_run": True,
                    "assignee_type":"agent", "assignee_id":developer,
                })
            return
        try:
            if run["status"] != "completed":
                raise ValueError("reviewer run did not complete")
            result = review_result(read_block(output(run), "pr-review"), claim)
        except (ValueError, TypeError, OSError) as err:
            result = {"outcome": "awaiting_verification", "summary": str(err), "findings": claim["previous"]}
        if result["outcome"] == "rework" and claim["reworks"] >= REWORK_LIMIT:
            # Two automatic developer/reviewer round trips per cycle; the third rework
            # returns the issue to whoever last pushed it into delivery.
            result["outcome"] = HANDBACK
            result["handback_to"] = self.last_pusher(claim["issue"], claim["project"])
        claim["target"] = {"pass": self.pass_target, "rework": self.delivery_status,
                           "owner": "blocked", "awaiting_verification": "blocked",
                           HANDBACK: self.policy.get("handback_status", "blocked")}[result["outcome"]]
        # Persist even a superseded receipt, including real findings and owner stops.
        self.set_state(claim, "result_intent", run["id"], result)
        if not review_evidence.source_matches(issue, claim):
            self.retire_scope(issue, claim)
            return
        if issue["status"] != REVIEW:
            self.set_state(claim, "uncertain")
            return
        self.apply_result(issue, claim, result)

    def apply_result(self, issue, claim, result):
        if not self.still_current(claim):
            self.set_state(claim, "stale")
            return
        # Re-read after GitHub I/O. The CAS below covers edits after this read.
        issue = self.native.cli("issue", "get", claim["issue"])
        if issue.get("project_id") != claim["project"]:
            return
        if not review_evidence.source_matches(issue, claim):
            self.retire_scope(issue, claim)
            return
        if (issue["status"] != REVIEW or issue.get("assignee_type") != "agent"
                or issue.get("assignee_id") != self.policy["reviewer"]):
            return
        change = {"status": claim["target"], "expected_revision": issue["revision"], "suppress_run": True}
        if result["outcome"] in {"owner", "awaiting_verification"} or (
                result["outcome"] == "pass" and self.policy["projects"][issue["project_id"]].get("review_all_bases")):
            if self.policy.get("owner"):
                change.update(assignee_type="member", assignee_id=self.policy["owner"])
        if result["outcome"] == "rework":
            change.update(
                assignee_type="agent", assignee_id=self.policy["projects"][issue["project_id"]]["developer"],
                suppress_run=False, handoff_note=encoded({"previous_review": result, "head": claim["head"]}),
            )
        if result["outcome"] == HANDBACK:
            change.update(self.handback_change(issue, claim, result))
        # Every attempt compares the observed issue revision. A response can be lost
        # after the server applies it, so reconcile the status before retrying.
        try:
            self.native.api("PUT", self.issue_path(issue["id"]), change)
        except HTTPError as error:
            if (result["outcome"] == HANDBACK and result.get("handback_to")
                    and error.code in (400, 403, 404, 422)):
                # The pusher cannot be assigned (removed, private, ...). Persist the
                # owner fallback; result_intent reconciliation retries with it.
                fallback = {**result, "handback_to": None, "handback_rejected": result["handback_to"]}
                self.set_state(claim, "result_intent", result=fallback)
                raise
            if error.code not in (408, 409, 412, 425, 429) and error.code < 500:
                self.set_state(claim, "result_write_blocked")
            raise
        if result["outcome"] == HANDBACK:
            with self.relay.db() as db:
                self.relay.fact(db, "team_review.handed_back", claim["issue"], {
                    "claim": claim["claim"], "to": result.get("handback_to"),
                    "assignee": {k: change.get(k) for k in ("assignee_type", "assignee_id")}})
        self.set_state(claim, "complete")

    def last_pusher(self, issue_id, project_id):
        """The task's own bot: the latest non-pipeline agent that moved it into delivery.

        Never derived from a person; each issue resolves its bot from its own history.
        Falls back to the latest non-pipeline agent that ran on this issue.
        """
        project = self.policy["projects"][project_id]
        pipeline = {project["developer"], self.policy["reviewer"]}
        merge_reviewer = self.merge_review_config.get("reviewer")
        if _text(merge_reviewer):
            pipeline.add(merge_reviewer)
        entries = self.native.cli("issue", "timeline", issue_id, "--activity-only", "--action", "status_changed")
        if isinstance(entries, dict):
            entries = entries.get("entries") or entries.get("timeline") or []
        for entry in sorted(entries, key=lambda e: e.get("created_at") or "", reverse=True):
            if (entry.get("action") == "status_changed" and entry.get("actor_type") == "agent"
                    and (entry.get("details") or {}).get("to") == self.delivery_status
                    and _text(entry.get("actor_id")) and entry["actor_id"] not in pipeline):
                return {"type": "agent", "id": entry["actor_id"]}
        runs = self.native.cli("issue", "runs", issue_id)
        for run in sorted(runs, key=lambda r: r.get("created_at") or "", reverse=True):
            if _text(run.get("agent_id")) and run["agent_id"] not in pipeline:
                return {"type": "agent", "id": run["agent_id"]}
        return None

    def handback_change(self, issue, claim, result):
        target = result.get("handback_to")
        note = self.handback_note(issue, claim, result)
        if target and target.get("type") == "agent":
            return {"assignee_type": "agent", "assignee_id": target["id"], "suppress_run": False,
                    "handoff_note": note}
        if self.policy.get("owner"):
            return {"assignee_type": "member", "assignee_id": self.policy["owner"], "handoff_note": note}
        return {}

    def handback_note(self, issue, claim, result):
        open_items = [f for f in result.get("findings") or [] if f.get("blocking")]
        lines = [
            f"【审查往返已达上限，交回推送者】{issue.get('identifier', '')} 的 PR #{claim['pr']}"
            f"（{claim['repo']}，head {claim['head'][:12]}）已连续 {claim['reworks'] + 1} 轮审查要求返工，"
            "自动往返已停止。你是最近一次把这张工单推进「推送中」的一方，现在交回给你。",
            "请和你的成员沟通下列仍未解决的问题，确定修复方案或争议结论；可以继续在原 PR 分支上修改。",
            f"处理完成后把工单改回「{self.delivery_status}」（推送中），会重新开始派审，"
            f"本轮最多自动往返 {REWORK_LIMIT} 次。",
            "未解决的问题：",
        ]
        for f in open_items:
            lines.append(f"- [{f.get('severity')}] {f.get('id')} {f.get('path')}:{f.get('line')}："
                         f"{f.get('actual')} → 期望：{f.get('expected')}")
        lines.append("审查摘要：" + str(result.get("summary", "")))
        lines.append("```review-handback\n" + encoded({"issue": claim["issue"], "pr": claim["pr"],
                     "repository": claim["repo"], "head": claim["head"], "findings": open_items}) + "\n```")
        return "\n".join(lines)

    def tick(self):
        with self.relay.db() as db:
            rows = db.execute("SELECT * FROM team_review WHERE state IN ('intent','running','uncertain','result_intent','scope_stale')").fetchall()
        for row in rows:
            self.observe(self.reconcile, row)
        if not self.policy["projects"]:
            return
        recoverable = {key for key, project in self.policy["projects"].items()
                       if project.get("recover_missing_handoff")}
        waking = set()
        if recoverable:
            for issue in self.issues_at(REVIEW, recoverable):
                if self.observe(self.recover_missing_handoff, issue) == "wake_developer":
                    waking.add(issue["id"])
        for issue in self.issues_at(self.delivery_status, self.policy["projects"]):
            # Give the native wakeup time to become visible in the runs list.
            if issue["id"] not in waking:
                self.observe(self.scan, issue)

    def issues_at(self, status, projects):
        offset, candidates = 0, []
        while True:
            page = self.native.cli("issue", "list", "--status", status, "--limit", "100", "--offset", str(offset))
            issues = page["issues"] if isinstance(page, dict) else page
            candidates.extend(issue for issue in issues if issue.get("project_id") in projects
                              and issue.get("assignee_type") == "agent")
            has_more = page["has_more"] if isinstance(page, dict) else len(issues) == 100
            if not issues or not has_more:
                return candidates
            offset += len(issues)

    def recover_missing_handoff(self, issue):
        if (issue.get("workspace_id") != self.relay.config["workspace_id"] or issue["status"] != REVIEW
                or issue.get("assignee_type") != "agent" or issue["assignee_id"] != self.policy["reviewer"]):
            return
        issue_id, project_id = issue["id"], issue["project_id"]
        runs = self.native.cli("issue", "runs", issue_id)
        if not runs:
            return
        run = runs[0]
        if (run.get("agent_id") != self.policy["reviewer"] or run.get("status") != "completed"
                or run.get("kind") != "direct" or run.get("workspace_id") != issue["workspace_id"]
                or run.get("issue_id") != issue_id or run.get("handoff_note")):
            return
        try:
            result = read_block(output(run), "pr-review")
        except (ValueError, TypeError):
            return
        if (result.get("outcome") != "awaiting_verification"
                or any(key not in result or result[key] is not None for key in ("claim", "base", "head"))):
            return

        project = self.policy["projects"][project_id]
        if not self.project_binding(project_id, project):
            return
        key = {"run": run["id"], "revision": issue["revision"]}
        with self.relay.db() as db:
            recovery = self.handoff_recovery_request(db, issue_id, key)
        if recovery is None:
            return
        if "mode" not in recovery:
            candidate, snap, _ = self.current_delivery(issue, project, runs)
            eligible = False
            if snap and snap.get("ci_status") != "unverified":
                status, _ = self.prepare_review(issue, project, snap, candidate["id"], check_only=True)
                eligible = status == "ready"
            mode = "reuse_delivery_receipt" if eligible else "wake_developer"
            with self.relay.db() as db:
                db.execute("BEGIN IMMEDIATE")
                recovery = self.handoff_recovery_request(db, issue_id, key)
                if recovery is None:
                    return
                if "mode" not in recovery:
                    recovery = {**key, "mode": mode}
                    self.relay.fact(db, "team_review.handoff_recovery_requested", issue_id, recovery)

        reuse = recovery["mode"] == "reuse_delivery_receipt"
        change = {
            "status": self.delivery_status, "expected_revision": issue["revision"], "suppress_run": reuse,
            "assignee_type": "agent", "assignee_id": project["developer"],
        }
        if not reuse:
            change["handoff_note"] = (
                "Reviewer reported a missing formal handoff. Resume delivery on this issue. "
                "Use the existing PR from the discussion if it is the matching Ready PR. Verify "
                "its repository, target branch and head in GitHub, and add an explicit "
                f"'Closes {issue['identifier']}' line to its body if absent. "
                "Preserve the existing code and validation scope where possible. Return the "
                "pr-delivery receipt with the actual head SHA in this run's final output. "
                f"Keep the issue in {self.delivery_status} so the controller can prepare the private mirror "
                "and start Review with a verified handoff."
            )
        self.native.api("PUT", self.issue_path(issue_id), change)
        with self.relay.db() as db:
            self.relay.fact(db, "team_review.handoff_recovered", issue_id, recovery)
        return recovery["mode"]

    def handoff_recovery_request(self, db, issue_id, key):
        if db.execute("""SELECT 1 FROM team_review WHERE issue=?
                       AND state IN ('preparing','intent','running','uncertain','result_intent','scope_stale')""",
                      (issue_id,)).fetchone():
            return None
        latest = db.execute("""SELECT kind, data FROM facts WHERE job=? AND kind IN
            ('team_review.intent','team_review.handoff_recovery_requested','team_review.handoff_recovered')
            ORDER BY id DESC LIMIT 1""", (issue_id,)).fetchone()
        if not latest or latest["kind"] == "team_review.intent":
            return key
        # Retry only the same revision and mode after an unconfirmed write.
        # A second skip must not recover again before a formal dispatch.
        if latest["kind"] == "team_review.handoff_recovery_requested":
            requested = json.loads(latest["data"])
            if all(requested.get(field) == value for field, value in key.items()):
                return {"mode": "wake_developer", **requested}
        return None

    def observe(self, action, item):
        try:
            return action(item)
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, KeyError) as exc:
            data = {"error_type": type(exc).__name__}
            if isinstance(exc, HTTPError):
                data["http_status"] = exc.code
            with self.relay.db() as db:
                self.relay.fact(db, "team_review.read_or_write_unconfirmed", dict(item).get("issue", dict(item).get("id")),
                                data)

    def scan(self, issue):
        project = self.delivery_project(issue)
        if not project:
            return
        runs = self.native.cli("issue", "runs", issue["id"])
        run, snap, defect = self.current_delivery(issue, project, runs)
        if snap:
            self.dispatch_delivery(issue, project, snap, run)
        elif defect:
            self.missing_delivery_receipt(issue, run, defect)
