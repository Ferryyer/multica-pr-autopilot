#!/usr/bin/python3
import os
import sys
from pathlib import Path

args = iter(sys.argv[1:])
forwarded = []
for arg in args:
    if arg in {"--mcp-config", "--permission-mode", "--settings"}:
        next(args)
    elif not arg.startswith(("--mcp-config=", "--permission-mode=", "--settings=")):
        forwarded.append(arg)

home = Path.home()
root = home / ".local/share/pr-reviewer-bot"
cwd = Path.cwd().resolve()
workspace_root = root / "workspaces"
if not cwd.is_relative_to(workspace_root):
    cwd = workspace_root
mirror = home / "data/multica-team-review/mirrors"
settings = root / "claude-settings.json"
claude = (root / "claude-path").read_text().strip()
command = [
    "/usr/bin/bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
    "--tmpfs", "/tmp", "--tmpfs", str(home),
    "--bind", str(root / "auth/claude"), str(home / ".claude"),
    "--ro-bind", str(mirror), str(mirror),
    "--ro-bind", str(cwd), str(cwd),
    "--ro-bind", str(settings), str(settings),
    "--ro-bind", str(root / "bin/autopilot-review-proof"), "/tmp/autopilot-review-proof",
    "--chdir", str(cwd), "--die-with-parent", "--",
    claude, *forwarded,
]
if "--version" not in forwarded and forwarded[:2] != ["auth", "status"]:
    expected_identity = (
        os.environ.get("AUTOPILOT_WORKSPACE_ID", "00000000-0000-4000-8000-000000000001"),
        os.environ.get("AUTOPILOT_REVIEWER_AGENT_ID", "00000000-0000-4000-8000-000000000003"),
    )
    if (os.environ.get("MULTICA_WORKSPACE_ID"), os.environ.get("MULTICA_AGENT_ID")) != expected_identity:
        sys.exit("This runtime is reserved for the PR Reviewer")
    os.environ.pop("MULTICA_TOKEN", None)
    # Load only the Multica context while ambient Claude settings stay disabled.
    if os.environ.get("MULTICA_TASK_ID"):
        brief_file = cwd / "CLAUDE.md"
        skill_file = cwd / ".claude/skills/pr-review/SKILL.md"
        for path in (brief_file, skill_file):
            if not path.is_file() or path.resolve() != path or path.stat().st_size > 100_000:
                sys.exit("Missing or invalid Multica review context")
        begin = "<!-- BEGIN MULTICA-RUNTIME (auto-managed; do not edit) -->"
        end = "<!-- END MULTICA-RUNTIME -->"
        _, marker, tail = brief_file.read_text().rpartition(begin)
        brief, closing, _ = tail.partition(end)
        if not (marker and closing and brief.strip()):
            sys.exit("Missing Multica-managed runtime brief")
        proof = (
            "For mandatory SHA-256 and frozen ref verification, use Bash with a single "
            "literal command /tmp/autopilot-review-proof CLAIM BASE HEAD POLICY "
            "CONTEXT_SHA256 POLICY_SHA256. Replace each word with the exact handoff values, "
            "without shell variables, pipes or other commands. The helper verifies both "
            "hashes and the fetched base, head and policy refs in the read-only mirror. "
            "Use the handoff and hash-verified context as the authoritative frozen account "
            "of the PR branches, mergeability, issue discussion and CI. Live GitHub and "
            "Multica calls are outside this review runtime."
        )
        command.extend(["--append-system-prompt", "\n\n".join((brief.strip(), skill_file.read_text(), proof))])
    command.extend([
        "--permission-mode", "dontAsk", "--setting-sources", "",
        "--system-prompt-snapshot", "off",
        "--strict-mcp-config", "--tools", "Read,Glob,Grep,Bash",
        "--settings", str(settings),
        "--allowedTools", "Bash(/tmp/autopilot-review-proof *)",
    ])
os.environ.update(
    CLAUDE_CONFIG_DIR=str(home / ".claude"),
    DISABLE_AUTOUPDATER="1",
    DISABLE_UPDATES="1",
    TMPDIR="/tmp", TMP="/tmp", TEMP="/tmp",
)
network_wrapper = os.environ.get("AUTOPILOT_NETWORK_RUN", "/usr/local/bin/sandbox-network-run")
os.execv(network_wrapper, [network_wrapper, *command])
