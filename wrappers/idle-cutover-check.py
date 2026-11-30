#!/usr/bin/python3
"""Read-only preflight for a human cutover window. Never installs/restarts services."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

PROFILES = {"delivery": "pr-delivery-bot", "reviewer": "pr-reviewer-bot"}
WORKSPACE = os.environ.get("AUTOPILOT_WORKSPACE_ID", "00000000-0000-4000-8000-000000000001")


def option(argv, key):
    values = []
    for i, arg in enumerate(argv):
        if arg == key:
            if i + 1 == len(argv):
                raise ValueError("Missing service option")
            values.append(argv[i + 1])
        elif arg.startswith(key + "="):
            values.append(arg.split("=", 1)[1])
    if len(values) != 1:
        raise ValueError("Service must specify exactly one " + key)
    return values[0]


def validate_config(current, candidate, service, home):
    profile = PROFILES[service]
    old, new = current["argv"], candidate["argv"]
    if not isinstance(old, list) or not isinstance(new, list):
        raise ValueError("Invalid service argv")
    daemon = option(old, "--daemon-id")
    uuid.UUID(daemon)
    if option(new, "--daemon-id") != daemon:
        raise ValueError("Original --daemon-id must be retained")
    for argv in (old, new):
        if option(argv, "--profile") != profile or "--foreground" not in argv:
            raise ValueError("Unexpected service profile or background daemon")
    # Preserve the complete command and unrelated service settings.
    if old != new or {k: v for k, v in current.items() if k != "env"} != {
            k: v for k, v in candidate.items() if k != "env"}:
        raise ValueError("Cutover may only update provider paths in env")
    env = candidate["env"]
    root = home / ".local/share" / profile
    if env.get("MULTICA_CODEX_PATH") != str(root / "bin/codex"):
        raise ValueError("MULTICA_CODEX_PATH must point to its guarded wrapper")
    if service == "reviewer" and env.get("MULTICA_ANTIGRAVITY_PATH") != str(root / "bin/agy"):
        raise ValueError("MULTICA_ANTIGRAVITY_PATH must point to its guarded wrapper")
    if "CODEX_HOME" in env:
        raise ValueError("Daemon must leave CODEX_HOME task-isolated")
    changed = {k for k in set(current.get("env", {})) | set(env)
               if current.get("env", {}).get(k) != env.get(k)}
    if not changed <= {"MULTICA_CODEX_PATH", "MULTICA_ANTIGRAVITY_PATH", "CODEX_HOME"}:
        raise ValueError("Unexpected service environment change")
    return profile, daemon


def validate_status(status, profile, daemon):
    if (status.get("status"), status.get("profile"), status.get("daemon_id")) != (
            "running", profile, daemon):
        raise ValueError("Daemon identity or readiness mismatch")
    for key in ("active_task_count", "running_task_count", "resource_wait_task_count",
                "pending_terminal_report_count", "failed_terminal_report_count"):
        if type(status.get(key)) is not int or status[key] != 0:
            raise ValueError("Daemon is busy or has unknown/unreported work")
    if WORKSPACE not in {w.get("id") for w in status.get("workspaces", [])}:
        raise ValueError("Expected workspace is missing")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service", choices=PROFILES, required=True)
    parser.add_argument("--current", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--multica", type=Path, required=True)
    args = parser.parse_args()
    try:
        if any(os.environ.get(k) for k in ("MULTICA_TASK_ID", "MULTICA_TOKEN", "MULTICA_AGENT_ID")):
            raise ValueError("Run from the owner's host terminal, outside a managed task")
        if not args.multica.is_absolute():
            raise ValueError("Use an absolute Multica CLI path")
        profile, daemon = validate_config(json.loads(args.current.read_text()),
                                         json.loads(args.candidate.read_text()), args.service, Path.home())
        result = subprocess.run([str(args.multica), "--profile", profile, "--workspace-id", WORKSPACE,
                                 "daemon", "status", "--output", "json"],
                                capture_output=True, text=True, timeout=15, check=True)
        validate_status(json.loads(result.stdout), profile, daemon)
        print("Idle preflight passed; daemon ID retained. No files changed or services restarted.")
        return 0
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        print("Cutover refused: invalid configuration, busy daemon or unavailable evidence", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
