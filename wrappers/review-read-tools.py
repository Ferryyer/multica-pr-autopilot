#!/usr/bin/python3
"""Small stdio MCP server: bounded file/Git reads and the trusted proof helper.

No arbitrary argv, shell, candidate program, hook, textconv or external diff.
"""
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys
import time

LIMIT = 2_000_000
COMMAND_TIMEOUT = 10
SHA = r"[0-9a-f]{40}"
CLAIM = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
TOOLS = [
    {"name": "read_file", "description": "Read task context/skills or mirror review-context JSON.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "list_files", "description": "List task context/skill files and available bare mirrors.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "git", "description": "Read pinned commits from a bare mirror; all refs are full SHAs.",
     "inputSchema": {"type": "object", "properties": {
         "repository": {"type": "string"},
         "action": {"enum": ["show", "diff", "log", "ls-tree", "merge-base", "rev-parse"]},
         "head": {"type": "string"}, "base": {"type": "string"}, "path": {"type": "string"}},
         "required": ["repository", "action", "head"]}},
    {"name": "proof", "description": "Verify frozen review refs and context/policy SHA-256 digests.",
     "inputSchema": {"type": "object", "properties": {k: {"type": "string"} for k in
         ("claim", "base", "head", "policy", "context_sha256", "policy_sha256")},
         "required": ["claim", "base", "head", "policy", "context_sha256", "policy_sha256"]}},
    {"name": "batch_proof", "description": "Verify frozen merge-review batch refs and batch context SHA-256.",
     "inputSchema": {"type": "object", "properties": {
         "repository": {"type": "string"}, "batch": {"type": "string"},
         "base": {"type": "string"}, "context_sha256": {"type": "string"},
         "items": {"type": "array", "items": {"type": "object", "properties": {
             "pr": {"type": "integer"}, "head": {"type": "string"}}, "required": ["pr", "head"]}}},
         "required": ["repository", "batch", "base", "context_sha256", "items"]}},
]


def matched(pattern, value):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("Invalid pinned reference")
    return value


def safe_path(path, roots):
    path = Path(path)
    if path.resolve(strict=True) != path or not any(path.is_relative_to(r) for r in roots):
        raise ValueError("Path is outside review material")
    return path


def run(argv):
    # Ignore GIT_CONFIG_COUNT, GIT_EXTERNAL_DIFF, PATH and other caller environment.
    env = {"PATH": "/usr/bin:/bin", "HOME": os.environ["AUTOPILOT_REVIEW_HOME"],
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    # Use one deadline for reading output and waiting for the child to exit.
    deadline = time.monotonic() + COMMAND_TIMEOUT
    data = bytearray()
    with subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired(argv, COMMAND_TIMEOUT)
                    chunk = os.read(process.stdout.fileno(), min(65536, LIMIT + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > LIMIT:
                        raise ValueError("Result exceeds review limit; narrow the file path")
            returncode = process.wait(timeout=max(0, deadline - time.monotonic()))
        finally:
            if process.returncode is None:
                process.kill()
                process.wait()
    if returncode:
        raise subprocess.CalledProcessError(returncode, argv)
    return data.decode("utf-8", errors="replace")


def call(name, args):
    mirror = Path(os.environ["AUTOPILOT_REVIEW_MIRRORS"])
    task = Path(os.environ["AUTOPILOT_REVIEW_TASK"])
    if name == "read_file":
        path = safe_path(args["path"], (task, mirror / "review-context"))
        if not path.is_file() or path.stat().st_size > LIMIT:
            raise ValueError("Invalid or oversized context file")
        return path.read_text()
    if name == "list_files":
        files = []
        for directory, dirs, names in os.walk(task, followlinks=False):
            dirs[:] = [d for d in dirs if not d.startswith(".") or d in {".claude", ".agents"}]
            files.extend(str(Path(directory) / n) for n in names)
            if len(files) > 1000:
                raise ValueError("Too many task files")
        return json.dumps({"task_files": sorted(files),
                           "mirrors": sorted(p.name for p in mirror.glob("*.git"))})
    if name == "proof":
        values = [matched(CLAIM, args["claim"])]
        values += [matched(SHA, args[k]) for k in ("base", "head", "policy")]
        values += [matched(r"[0-9a-f]{64}", args[k]) for k in ("context_sha256", "policy_sha256")]
        return run(["/usr/bin/python3", "/tmp/autopilot-review-proof", *values])
    if name == "batch_proof":
        repo_name = matched(r"[A-Za-z0-9_.-]+\.git", args["repository"])
        batch = matched(CLAIM, args["batch"])
        base = matched(SHA, args["base"])
        digest = matched(r"[0-9a-f]{64}", args["context_sha256"])
        raw_items = args.get("items")
        if not isinstance(raw_items, list) or not (1 <= len(raw_items) <= 10):
            raise ValueError("Invalid batch items")
        pairs = []
        for entry in raw_items:
            if not isinstance(entry, dict) or type(entry.get("pr")) is not int or entry["pr"] < 1:
                raise ValueError("Invalid batch item PR")
            pairs.append(f"{entry['pr']}:{matched(SHA, entry.get('head'))}")
        return run(["/usr/bin/python3", "/tmp/autopilot-review-proof", "--batch",
                    repo_name, batch, base, digest, *pairs])
    if name != "git":
        raise ValueError("Unknown read-only tool")
    repository = matched(r"[A-Za-z0-9_.-]+\.git", args["repository"])
    repo = safe_path(mirror / repository, (mirror,))
    head = matched(SHA, args["head"])
    path = args.get("path", "")
    if not isinstance(path, str) or "\0" in path or path.startswith("/") or ".." in Path(path).parts:
        raise ValueError("Invalid repository path")
    git = ["/usr/bin/git", "--no-pager", "-c", "core.hooksPath=/dev/null",
           "-c", "core.fsmonitor=false", "-c", "diff.external=", "--git-dir=" + str(repo)]
    action = args["action"]
    if action == "show":
        argv = ["show", "--no-ext-diff", "--no-textconv", head + (":" + path if path else "")]
    elif action in {"diff", "log", "merge-base"}:
        base = matched(SHA, args["base"])
        if action == "diff":
            argv = ["diff", "--no-ext-diff", "--no-textconv", base, head, "--"] + ([path] if path else [])
        elif action == "log":
            argv = ["log", "--max-count=100", base + ".." + head, "--"] + ([path] if path else [])
        else:
            argv = ["merge-base", base, head]
    elif action == "ls-tree":
        argv = ["ls-tree", "-r", head, "--"] + ([path] if path else [])
    elif action == "rev-parse":
        argv = ["rev-parse", "--verify", head + "^{commit}"]
    else:
        raise ValueError("Unsupported read-only Git action")
    return run(git + argv)


def serve():
    while line := sys.stdin.buffer.readline(LIMIT + 1):
        if len(line) > LIMIT:
            return 1
        request = json.loads(line)
        if "id" not in request:
            continue
        try:
            method = request["method"]
            if method == "initialize":
                result = {"protocolVersion": request.get("params", {}).get("protocolVersion", "2024-11-05"),
                          "capabilities": {"tools": {}},
                          "serverInfo": {"name": "autopilot_review", "version": "1"}}
            elif method == "tools/list":
                result = {"tools": [dict(t, annotations={"readOnlyHint": True}) for t in TOOLS]}
            elif method == "tools/call":
                params = request["params"]
                result = {"content": [{"type": "text", "text": call(params["name"], params.get("arguments", {}))}]}
            elif method == "ping":
                result = {}
            else:
                raise ValueError("Unsupported MCP method")
            reply = {"jsonrpc": "2.0", "id": request["id"], "result": result}
        except (ValueError, KeyError, OSError, subprocess.SubprocessError):
            reply = {"jsonrpc": "2.0", "id": request["id"], "error": {
                "code": -32602, "message": "Invalid or unavailable read-only review material"}}
        print(json.dumps(reply), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(serve())
