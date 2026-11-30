#!/usr/bin/python3
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

UUID_RE = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
SHA_RE = r"[0-9a-f]{40}"
DIGEST_RE = r"[0-9a-f]{64}"
mirror = Path.home() / "data/multica-team-review/mirrors"


def git_in(repo, *args):
    return subprocess.check_output(
        ["/usr/bin/git", f"--git-dir={repo}", *args],
        env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
             "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0"},
        stderr=subprocess.DEVNULL, timeout=8)


if sys.argv[1:2] == ["--batch"]:
    if len(sys.argv) < 7 or len(sys.argv) > 16:
        sys.exit("Usage: autopilot-review-proof --batch REPO_GIT BATCH BASE CONTEXT_SHA256 PR:HEAD...")
    repo_name, batch, base, context_sha, *pairs = sys.argv[2:]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.git", repo_name):
        sys.exit("Invalid mirror repository")
    if not re.fullmatch(UUID_RE, batch) or not re.fullmatch(SHA_RE, base) or not re.fullmatch(DIGEST_RE, context_sha):
        sys.exit("Invalid batch proof arguments")
    repo = mirror / repo_name
    context = mirror / "review-context" / f"merge-batch-{batch}-{context_sha}.json"
    if repo.resolve() != repo or context.resolve() != context:
        sys.exit("Unexpected review material path")
    raw = context.read_bytes()
    parsed = json.loads(raw)
    if hashlib.sha256(raw).hexdigest() != context_sha or parsed.get("batch") != batch or parsed.get("base") != base:
        sys.exit("Batch context does not match the claim")
    if git_in(repo, "rev-parse", "--verify", f"refs/autopilot-merge/{batch}/base").decode().strip() != base:
        sys.exit("Frozen batch base ref does not match")
    checked_prs = []
    for item in pairs:
        m = re.fullmatch(r"([1-9][0-9]*):(" + SHA_RE + r")", item)
        if not m:
            sys.exit("Invalid PR:HEAD pair")
        pr_num, head_sha = int(m[1]), m[2]
        if git_in(repo, "rev-parse", "--verify", f"refs/autopilot-merge/{batch}/pr-{pr_num}").decode().strip() != head_sha:
            sys.exit(f"Frozen PR #{pr_num} ref does not match")
        checked_prs.append({"pr": pr_num, "head": head_sha})
    print(json.dumps({"batch": batch, "base": base, "context_sha256": context_sha,
                      "items": checked_prs, "verified": True}))
    sys.exit(0)

if len(sys.argv) != 7:
    sys.exit("Usage: autopilot-review-proof CLAIM BASE HEAD POLICY CONTEXT_SHA256 POLICY_SHA256")
claim, base, head, policy, context_sha, policy_sha = sys.argv[1:]
if not re.fullmatch(UUID_RE, claim):
    sys.exit("Invalid review claim")
if not all(re.fullmatch(SHA_RE, s) for s in (base, head, policy)):
    sys.exit("Invalid review commit")
if not all(re.fullmatch(DIGEST_RE, s) for s in (context_sha, policy_sha)):
    sys.exit("Invalid review digest")

directory = mirror / "review-context"
# Current controllers freeze <claim>-<context_sha256>.json; older claims used <claim>.json.
context = directory / f"{claim}-{context_sha}.json"
if not context.exists() and not context.is_symlink():
    context = directory / f"{claim}.json"
if context.resolve() != context:
    sys.exit("Unexpected review material path")
context_bytes = context.read_bytes()
parsed_context = json.loads(context_bytes)
if hashlib.sha256(context_bytes).hexdigest() != context_sha or parsed_context.get("claim") != claim:
    sys.exit("Review context does not match the claim")

repo_slug = parsed_context.get("repo")
if isinstance(repo_slug, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo_slug):
    repo_name = repo_slug.replace("/", "--") + ".git"
else:
    repo_name = os.environ.get("AUTOPILOT_REVIEW_REPO", "your-org--your-repo.git")
if not re.fullmatch(r"[A-Za-z0-9_.-]+\.git", repo_name):
    sys.exit("Invalid mirror repository")
repo = mirror / repo_name
if repo.resolve() != repo:
    sys.exit("Unexpected review material path")

for ref, expected in (("base", base), ("head", head), ("policy", policy)):
    if git_in(repo, "rev-parse", "--verify", f"refs/autopilot-review/{claim}/{ref}").decode().strip() != expected:
        sys.exit(f"Frozen {ref} ref does not match the claim")
if hashlib.sha256(git_in(repo, "show", f"{policy}:REVIEW.md")).hexdigest() != policy_sha:
    sys.exit("REVIEW.md does not match the claim")
print(json.dumps({"claim": claim, "base": base, "head": head, "policy": policy,
                  "context_sha256": context_sha, "policy_sha256": policy_sha, "verified": True}))
