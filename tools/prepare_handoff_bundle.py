#!/usr/bin/env python3
"""Check committed history and prepare a private, incremental Git bundle."""

import argparse
from contextlib import ExitStack
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory


SHA = re.compile(rb"[0-9a-f]{40}")
ISSUE = re.compile(r"[A-Za-z][A-Za-z0-9-]*-[0-9]+|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
ABSOLUTE_PATH = re.compile(r"(?<![\w./+@%~-])(?:[A-Za-z]:)?[/\\]")
REF_HEADS = "refs/heads/"
REF_REMOTES = "refs/remotes/"

CONTENT_RULES = (
    ("private-key", re.compile(rb"-----BEGIN (?:[A-Z0-9]{1,16} ){0,5}PRIVATE KEY-----")),
    ("github-token", re.compile(rb"(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{20}")),
    ("api-token", re.compile(rb"(?<![A-Za-z0-9_])(?:sk-|xox[baprs]-)[A-Za-z0-9_-]{20}")),
    ("aws-access-key", re.compile(rb"(?:AKIA|ASIA)[A-Z0-9]{16}")),
    ("sqlite-database", re.compile(rb"SQLite format 3\x00")),
)
# The longest signature is shorter than this overlap, including lookbehind.
SIGNATURE_OVERLAP = 128


class HandoffError(Exception):
    pass


class Git:
    def __init__(self, repo):
        self.args = ["git", "-C", os.fspath(repo), "-c", "core.fsmonitor=false"]
        self.env = os.environ.copy()
        for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                     "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                     "GIT_NAMESPACE", "GIT_SHALLOW_FILE"):
            self.env.pop(name, None)
        self.env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1",
                        GIT_GRAFT_FILE=os.devnull, GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")

    def run(self, *args, error=None):
        # Git diagnostics can quote commit subjects, paths and config. Keep them private.
        result = subprocess.run([*self.args, *args], env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, umask=0o077)
        if result.returncode:
            raise HandoffError(error or f"git {args[0]} failed")
        return result.stdout

    def branch(self, branch):
        if branch.startswith("-"):
            raise HandoffError("invalid branch name")
        self.run("check-ref-format", REF_HEADS + branch, error="invalid branch name")
        return branch

    def commit(self, ref):
        value = self.run("rev-parse", "--verify", "--end-of-options", ref + "^{commit}",
                         error="base or head branch does not resolve to a commit").strip()
        if not SHA.fullmatch(value):
            raise HandoffError("base and head must be full 40-character Git commit IDs")
        return value.decode("ascii")


def path_rule(path):
    parts = path.lower().split(b"/")
    for part in parts:
        # Public .env templates are allowed and their contents are still scanned.
        if part == b".env" or (part.startswith(b".env.") and part not in
                               {b".env.example", b".env.sample", b".env.template"}):
            return "environment-file"
        if part in {b"auth.json", b"hosts.yml", b"hosts.yaml", b"credentials.json",
                    b".git-credentials", b".netrc"}:
            return "credential-file"
        if part.endswith((b".pem", b".key", b".p12", b".pfx", b".ppk")) or (
                part.startswith((b"id_rsa", b"id_dsa", b"id_ecdsa", b"id_ed25519"))
                and not part.endswith(b".pub")):
            return "private-key-path"
        if part in {b".runtime", b"events.ndjson"} or part.endswith(
                (b".sqlite", b".sqlite3", b".sqlite-wal", b".sqlite3-wal", b".sqlite3-shm")):
            return "runtime-state"
    if b"verification" in parts[:-1] and parts[-1].endswith(b".txt"):
        return "verification-log"
    return content_rule(path)


def content_rule(data, start=0):
    for category, pattern in CONTENT_RULES:
        if pattern.search(data, start):
            return category
    return None


def display_path(path):
    parts = [b"[redacted]" if content_rule(part) else part for part in path.split(b"/")]
    return json.dumps(os.fsdecode(b"/".join(parts)))


def check_worktree(git):
    status = git.run("status", "--porcelain=v1", "-z", "--untracked-files=all",
                     "--ignore-submodules=none", "--no-renames")
    if status:
        for entry in status.split(b"\0")[:-1]:
            path = entry[3:]
            if category := path_rule(path):
                raise HandoffError(f"working tree is dirty ({entry[:2].decode('ascii').strip()}) "
                                   f"{display_path(path)} [{category}]")
        raise HandoffError("working tree is dirty (staged, unstaged, or untracked changes)")


def resolve_refs(git, args):
    current = git.run("symbolic-ref", "--quiet", "HEAD", error="detached HEAD is not supported")
    head = args.head_ref if args.head_ref is not None else os.fsdecode(current.rstrip(b"\n"))
    head = git.branch(head.removeprefix(REF_HEADS))
    if args.base_ref is not None:
        base_ref = os.fsdecode(git.run(
            "rev-parse", "--symbolic-full-name", "--verify", "--end-of-options", args.base_ref,
            error="base ref must resolve to a local or remote-tracking branch").rstrip(b"\n"))
        if base_ref.startswith(REF_HEADS):
            target = base_ref.removeprefix(REF_HEADS)
        elif base_ref.startswith(REF_REMOTES) and not base_ref.endswith("/HEAD"):
            _, _, target = base_ref.removeprefix(REF_REMOTES).partition("/")
        else:
            raise HandoffError("base ref must resolve to a local or remote-tracking branch")
        target = git.branch(target)
    else:
        target = git.branch(args.target_branch if args.target_branch is not None else "main")
        base_ref = REF_REMOTES + "origin/" + target
    return target, git.commit(base_ref), head, git.commit(REF_HEADS + head)


def scan_object(objects, oid, kind):
    objects.stdin.write(oid + b"\n")
    objects.stdin.flush()
    header = objects.stdout.readline().split()
    if len(header) != 3 or header[:2] != [oid, kind] or not header[2].isdigit():
        raise HandoffError("Git object is missing or unreadable")
    remaining = int(header[2])
    tail = b""
    while remaining:
        chunk = objects.stdout.read(min(remaining, 128 * 1024))
        if not chunk:
            raise HandoffError("Git object is truncated")
        remaining -= len(chunk)
        window = tail + chunk
        # Keep one byte of left context so lookbehind is valid at chunk boundaries.
        if category := content_rule(window, start=1 if tail else 0):
            return category
        tail = window[-SIGNATURE_OVERLAP:]
    if objects.stdout.read(1) != b"\n":
        raise HandoffError("Git object is truncated")
    return None


def scan_history(git, commits):
    scanned_blobs = set()
    with subprocess.Popen([*git.args, "cat-file", "--batch"], env=git.env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as objects:
        try:
            for commit in commits:
                sha = commit.decode("ascii")
                if category := scan_object(objects, commit, b"commit"):
                    raise HandoffError(f"{sha} <commit metadata> [{category}]")
                tree = git.run("ls-tree", "-r", "-t", "-z", "--full-tree", sha)
                for entry in tree.split(b"\0")[:-1]:
                    header, path = entry.split(b"\t", 1)
                    _, kind, oid = header.split()
                    if category := path_rule(path):
                        raise HandoffError(f"{sha} {display_path(path)} [{category}]")
                    if kind == b"blob" and oid not in scanned_blobs:
                        if category := scan_object(objects, oid, kind):
                            raise HandoffError(f"{sha} {display_path(path)} [{category}]")
                        scanned_blobs.add(oid)
        finally:
            # A rejected object can still be streaming into the pipe.
            objects.stdin.close()
            objects.stdout.close()
    if objects.returncode:
        raise HandoffError("git cat-file failed")


def check_comment_text(metadata):
    home_names = {Path.home().name, getpass.getuser()}
    home_names.discard("")
    for field in ("issue", "target_branch", "head_ref", "bundle_filename", "test_summary"):
        value = metadata[field]
        if not value.strip() or len(value.splitlines()) != 1 or not value.isprintable():
            raise HandoffError(f"{field} must be nonempty single-line text")
        if ABSOLUTE_PATH.search(value) or any(
                re.search(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", value, re.IGNORECASE)
                for name in home_names):
            raise HandoffError(f"{field} must exclude local paths and HOME usernames")
        if content_rule(value.encode("utf-8")):
            raise HandoffError(f"{field} contains a credential signature")


def output_path(path):
    if not path.name or path.name == "..":
        raise HandoffError("an output must name a new file")
    path = path.parent.resolve(strict=True) / path.name
    if os.path.lexists(path):
        raise HandoffError("output files must not already exist")
    return path


def make_outputs(git, metadata, bundle, comment):
    head_ref = REF_HEADS + metadata["head_ref"]
    with ExitStack() as stack:
        bundle_dir = Path(stack.enter_context(TemporaryDirectory(dir=bundle.parent)))
        comment_dir = Path(stack.enter_context(TemporaryDirectory(dir=comment.parent)))
        staged_bundle = bundle_dir / "handoff.bundle"
        staged_comment = comment_dir / "comment.md"
        git.run("bundle", "create", staged_bundle, head_ref, "^" + metadata["base"],
                error="git bundle create failed")
        staged_bundle.chmod(0o600)
        git.run("bundle", "verify", staged_bundle, error="git bundle verify failed")
        exported = git.run("bundle", "list-heads", staged_bundle, error="git bundle list-heads failed")
        if exported != os.fsencode(f"{metadata['head']} {head_ref}\n"):
            raise HandoffError("bundle head does not match the scanned branch and commit")
        with staged_bundle.open("rb") as stream:
            # The bundle header can carry subjects from excluded prerequisite commits.
            for line in stream:
                if line == b"\n":
                    break
                if line.startswith(b"-") and (category := content_rule(line[42:])):
                    sha = line[1:41]
                    if not SHA.fullmatch(sha):
                        raise HandoffError("invalid bundle prerequisite")
                    raise HandoffError(f"{sha.decode('ascii')} <bundle prerequisite subject> [{category}]")
            stream.seek(0)
            metadata["bundle_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        with os.fdopen(os.open(staged_comment, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                       "w", encoding="utf-8") as stream:
            stream.write(f"工单 {metadata['issue']} 的增量 Git bundle 已检查 "
                         f"{metadata['commit_count']} 个提交，交接提交为 `{metadata['head']}`。\n\n"
                         "```bundle-handoff\n"
                         + json.dumps(metadata, ensure_ascii=False, indent=2) + "\n```\n")
        # Publish only verified files, without overwriting an output created concurrently.
        os.link(staged_bundle, bundle)
        try:
            os.link(staged_comment, comment)
        except OSError:
            if bundle.exists() and bundle.samefile(staged_bundle):
                bundle.unlink()
            raise


def upload_command(issue, bundle, comment):
    cwd = Path.cwd()
    directory = cwd if all(path.is_relative_to(cwd) for path in (bundle, comment)) else Path(
        os.path.commonpath([bundle.parent, comment.parent]))
    cli = '"$MULTICA_CLI_PATH" issue '
    upload = cli + shlex.join(["comment", "add", issue, "--content-file", "./" + str(comment.relative_to(directory)),
                               "--attachment", "./" + str(bundle.relative_to(directory))])
    command = upload + " && " + cli + shlex.join(["status", issue, "started_3"])
    if directory != cwd:
        return f"(cd {shlex.quote('./' + os.path.relpath(directory, cwd))} && {command})"
    return command


def prepare(args):
    if not ISSUE.fullmatch(args.issue):
        raise HandoffError("issue must be a Multica identifier or UUID")
    bundle = output_path(args.output_bundle)
    comment = output_path(args.output_comment)
    if bundle == comment:
        raise HandoffError("bundle and comment outputs must be different files")

    git = Git(args.repo)
    if git.run("rev-parse", "--is-inside-work-tree").strip() != b"true":
        raise HandoffError("repo must be a Git working tree")
    if git.run("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise HandoffError("a complete Git history is required")
    check_worktree(git)
    target, base, head_ref, head = resolve_refs(git, args)
    if base == head:
        raise HandoffError("base and head are identical; no new commits to bundle")
    git.run("merge-base", "--is-ancestor", base, head, error="base is not an ancestor of head")
    commits = git.run("rev-list", f"{base}..{head}").splitlines()
    if not commits or any(not SHA.fullmatch(commit) for commit in commits):
        raise HandoffError("invalid or empty commit range")

    metadata = dict(issue=args.issue, target_branch=target, base=base, head_ref=head_ref, head=head,
                    bundle_filename=bundle.name, commit_count=len(commits), test_summary=args.test_summary)
    check_comment_text(metadata)
    scan_history(git, commits)
    make_outputs(git, metadata, bundle, comment)
    return {**metadata, "upload_command": upload_command(args.issue, bundle, comment)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True, help="member's Git working tree")
    parser.add_argument("--issue", required=True, help="Multica issue identifier")
    base = parser.add_mutually_exclusive_group()
    base.add_argument("--target-branch", help="branch at origin (default: main)")
    base.add_argument("--base-ref", help="local or remote-tracking branch ref (default: origin/main)")
    parser.add_argument("--head-ref", help="local branch (default: current branch)")
    parser.add_argument("--output-bundle", type=Path, required=True, help="path to a new bundle file")
    parser.add_argument("--output-comment", type=Path, required=True, help="path to a new Markdown file")
    parser.add_argument("--test-summary", required=True, help="single-line summary of actual test results")
    try:
        result = prepare(parser.parse_args(argv))
    except HandoffError as exc:
        print(f"handoff refused: {exc}", file=sys.stderr)
        return 1
    except (OSError, UnicodeError, ValueError):
        print("handoff refused: unable to read the repository or write the output files", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
