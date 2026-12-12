"""Preview the effect of earlier open pull requests without writing shared refs."""

from datetime import datetime
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import quote

SHA = re.compile(r"[0-9a-f]{40}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def merge_tree(git, base, head):
    result = git("merge-tree", "--write-tree", "--name-only", "-z", base, head, check=False)
    if result.returncode not in (0, 1):
        result.check_returncode()
    parts = result.stdout.split(b"\0")
    tree = parts[0].decode()
    if not SHA.fullmatch(tree):
        raise ValueError("Missing preview tree")
    paths = []
    if result.returncode:
        for value in parts[1:]:
            if not value:
                break
            paths.append(os.fsdecode(value))
        if not paths:
            raise ValueError("Missing conflict paths")
    return tree, paths


def changed_paths(git, base, head):
    """Include both sides of a move when checking which paths two PRs touch."""
    result = git("diff", "--no-renames", "--name-only", "-z", f"{base}...{head}")
    return {os.fsdecode(path) for path in result.stdout.split(b"\0") if path}


def preview(git, base, head, older):
    """Compare each older PR independently on the same fixed target."""
    _, direct = merge_tree(git, base, head)
    paths = changed_paths(git, base, head)
    results = []
    for prior in older:
        ref = f'refs/preview/pr/{prior["pr"]}'
        prior_head = prior["head"]
        row = dict(prior)
        actual = git("rev-parse", "--verify", ref).stdout.decode().strip()
        if actual != prior_head:
            results.append(dict(row, status="head_changed"))
            continue
        overlap = sorted(paths & changed_paths(git, base, prior_head))
        tree, old_conflicts = merge_tree(git, base, prior_head)
        row.update(overlap_paths=overlap[:20], overlap_count=len(overlap))
        if old_conflicts:
            row.update(status="older_conflicts_with_base", paths=old_conflicts[:20], count=len(old_conflicts))
        else:
            # The delivery controller uses GitHub squash merges.
            tip = git("-c", "user.name=PR preview", "-c", "user.email=preview@example.invalid",
                      "commit-tree", tree, "-p", base,
                      "-m", "Temporary PR order preview").stdout.decode().strip()
            _, after = merge_tree(git, tip, head)
            additional = sorted(set(after) - set(direct))
            row.update(status="conflict" if after else "clean", paths=after[:20], count=len(after),
                       additional_paths=additional[:20], additional_count=len(additional))
        results.append(row)
    return {"status": "partial" if any(x["status"] == "head_changed" for x in results) else "checked",
            "base": base, "head": head, "direct_conflicts": direct[:20],
            "direct_conflict_count": len(direct), "older_prs": results}


def collect(github, claim):
    repo, base, head = (claim[k] for k in ("repo", "base", "head"))
    if not REPO.fullmatch(repo) or not all(SHA.fullmatch(x) for x in (base, head)):
        raise ValueError("Invalid PR preview input")
    timestamp = claim.get("pr_created_at")
    if not isinstance(timestamp, str):
        raise ValueError("Missing PR creation timestamp")
    created = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    branch = claim["base_ref"]
    pages = github(f"repos/{repo}/pulls?state=open&base={quote(branch, safe='')}"
                   "&sort=created&direction=asc&per_page=100", paginate=True)
    earlier = {}
    for page in pages:
        for pr in page:
            number = pr["number"]
            if (type(number) is not int or number < 1 or number == claim["pr"]
                    or pr["state"] != "open" or pr["base"]["ref"] != branch
                    or pr["base"]["repo"]["full_name"].casefold() != repo.casefold()):
                continue
            order = (datetime.fromisoformat(pr["created_at"].replace("Z", "+00:00")), number)
            if order >= (created, claim["pr"]):
                continue
            earlier[number] = (order, {"pr": number, "head": pr["head"]["sha"], "draft": pr["draft"]})
    older = [row for _, row in sorted(earlier.values())]
    if any(not SHA.fullmatch(row["head"]) for row in older):
        raise ValueError("Invalid pending PR head")
    objects = Path(claim["git_dir"]).resolve() / "objects"
    with TemporaryDirectory(prefix="pr-order-preview-") as directory:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")

        def git(*args, check=True):
            return subprocess.run(["git", "-C", directory, "-c", "core.hooksPath=/dev/null", *args],
                                  env=env, capture_output=True, check=check, timeout=75)

        git("init", "--bare", "--quiet")
        (Path(directory) / "objects/info/alternates").write_text(str(objects) + "\n")
        if older:
            refs = [f'+refs/pull/{row["pr"]}/head:refs/preview/pr/{row["pr"]}' for row in older]
            git("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
                "fetch", "--no-tags", "--quiet", f"https://github.com/{repo}.git", *refs)
        return dict(preview(git, base, head, older), base_ref=branch)


def review_context(github, claim):
    try:
        return collect(github, claim)
    except (KeyError, TypeError, ValueError, OSError, HTTPError, subprocess.SubprocessError) as error:
        return {"status": "unavailable", "reason": type(error).__name__,
                "base_ref": claim["base_ref"], "base": claim["base"], "head": claim["head"]}
