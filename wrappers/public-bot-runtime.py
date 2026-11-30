#!/usr/bin/python3
"""Public bot entrypoints; install beside the three shell wrappers."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

WORKSPACE = os.environ.get("AUTOPILOT_WORKSPACE_ID", "00000000-0000-4000-8000-000000000001")
AGENTS = {
    "delivery": os.environ.get("AUTOPILOT_DELIVERY_AGENT_ID", "00000000-0000-4000-8000-000000000002"),
    "codex": os.environ.get("AUTOPILOT_REVIEWER_AGENT_ID", "00000000-0000-4000-8000-000000000003"),
    "agy": os.environ.get("AUTOPILOT_REVIEWER_AGENT_ID", "00000000-0000-4000-8000-000000000003"),
}
SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin"
SAFE_ENV = {"HOME", "LANG", "LC_ALL", "TERM", "TZ", "HTTP_PROXY", "HTTPS_PROXY",
            "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy"}
TASK_ENV = {"MULTICA_WORKSPACE_ID", "MULTICA_AGENT_ID", "MULTICA_TASK_ID",
            "MULTICA_SERVER_URL", "MULTICA_DAEMON_PORT", "MULTICA_CLI_PATH",
            "MULTICA_TASK_CONFIG_ROOT"}


def checked(path):
    path = Path(path)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("Missing, noncanonical or symlinked runtime path")
    return path


def task_directory(root, cwd):
    workspaces = checked(root / "workspaces")
    cwd = checked(cwd)
    parts = cwd.relative_to(workspaces).parts
    if not parts:
        raise ValueError("A single task workspace is required")
    # Current Multica layout: workspaces/<workspace>/<run>/workdir, with
    # codex-home beside workdir. Never bind the enclosing workspace's other runs.
    for parent in (cwd, *cwd.parents):
        if parent == workspaces:
            break
        if parent.name == "workdir" and parent.parent != workspaces:
            return checked(parent.parent)
    # Legacy installations launched directly in workspaces/<task>.
    if len(parts) == 1:
        return checked(cwd)
    raise ValueError("Cannot identify an isolated task workdir")


def reviewer_args(kind, args):
    # Strip daemon-injected permission/config overrides (matching reviewer-claude.py)
    # while forwarding model/prompt options and failing closed on unknown flags.
    if kind == "codex":
        values = {"--model", "-m"}
        switches = {"--stdio"}
        commands = {"app-server", "exec", "review"}
        strip_switches = {"--dangerously-bypass-approvals-and-sandbox"}
        strip_values = {"--sandbox", "-s", "--ask-for-approval", "-a"}
    else:
        values = {"--model", "--effort", "--input-format", "--output-format",
                  "--print-timeout", "--json-schema"}
        switches = set()
        commands = {"acp"}
        strip_switches = {"--dangerously-skip-permissions", "--sandbox", "--disable-slash-commands"}
        strip_values = {"--settings", "--add-dir", "--conversation", "--resume", "-r"}
    prompt_flags = {"-p", "--print", "--prompt"} if kind == "agy" else set()
    out, i = [], 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return out + args[i:]
        key, sep, value = arg.partition("=")
        if key in prompt_flags:
            if sep:
                out.extend((key, value))
            else:
                i += 1
                if i == len(args):
                    raise ValueError("Missing prompt value")
                out.extend((arg, args[i]))
        elif key == "--log-file" and kind == "agy":
            if not sep:
                i += 1
                if i == len(args):
                    raise ValueError("Missing log-file value")
            out.extend(("--log-file", "/tmp/agy.log"))
        elif key == "--mode" and kind == "agy":
            if not sep and i + 1 < len(args) and not args[i + 1].startswith("-"):
                i += 1
        elif key in ("-c", "--config") and kind == "codex":
            if not sep:
                i += 1
                if i == len(args):
                    raise ValueError("Missing codex config value")
                value = args[i]
            cfg_key = value.partition("=")[0].strip()
            if cfg_key in {"model", "model_reasoning_effort"}:
                out.extend(("-c", value))
        elif key in strip_values:
            if not sep:
                i += 1
                value = args[i] if i < len(args) else ""
            if not value or (not sep and value.startswith("-")):
                raise ValueError("Missing stripped option value")
        elif arg in strip_switches:
            pass
        elif key in values:
            if sep:
                if not value:
                    raise ValueError("Missing provider option value")
                out.append(arg)
            else:
                i += 1
                if i == len(args) or args[i].startswith("-"):
                    raise ValueError("Missing provider option value")
                out.extend((arg, args[i]))
        elif arg in switches or (i == 0 and arg in commands):
            out.append(arg)
        elif key == "--listen" and kind == "codex":
            if not sep:
                i += 1
                value = args[i] if i < len(args) else ""
            if value != "stdio://":
                raise ValueError("Reviewer transport must be stdio")
            out.extend(("--listen", "stdio://"))
        else:
            raise ValueError("Unsupported reviewer option; use -- before a literal prompt")
        i += 1
    return out


def allowed_agents(kind, review):
    allowed = {AGENTS[kind]}
    if kind in ("codex", "agy"):
        extra = review / "reviewer-agents.json"
        if extra.is_symlink():
            raise ValueError("Symlinked reviewer-agents.json")
        if extra.is_file():
            items = json.loads(extra.read_text())
            if not isinstance(items, list) or any(not isinstance(x, str) or not x for x in items):
                raise ValueError("Invalid reviewer-agents.json")
            allowed.update(items)
    return allowed


def plan(kind, args, env, cwd, policy_dir):
    home = checked(env["HOME"])
    review = home / ".local/share/pr-reviewer-bot"
    root = home / ".local/share/pr-delivery-bot" if kind == "delivery" else review
    probe = args in (["--version"], ["-V"])
    if not probe and (
            env.get("MULTICA_WORKSPACE_ID") != WORKSPACE
            or env.get("MULTICA_AGENT_ID") not in allowed_agents(kind, review)):
        raise ValueError("Reserved workspace and agent")
    child_env = {k: v for k, v in env.items() if k in SAFE_ENV or (not probe and k in TASK_ENV)}
    child_env.update(PATH=SYSTEM_PATH, TMPDIR="/tmp", TMP="/tmp", TEMP="/tmp",
                     XDG_CONFIG_HOME="/tmp/config", XDG_CACHE_HOME="/tmp/cache",
                     XDG_DATA_HOME="/tmp/data", XDG_STATE_HOME="/tmp/state")
    command = ["/usr/bin/bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
               "--unshare-ipc", "--unshare-uts", "--new-session",
               "--tmpfs", "/tmp", "--tmpfs", str(home), "--die-with-parent"]

    def bind(source, target=None, writable=False):
        source = checked(source)
        command.extend(("--bind" if writable else "--ro-bind", str(source), str(target or source)))

    binary = home / ".local/bin/agy" if kind == "agy" else (
        home / ".local/share/multica-runtime/codex/0.172.0/bin/codex")
    bind(binary)
    if probe:
        command.extend(("--chdir", "/tmp", "--", str(binary), "--version"))
        return command, child_env

    task = task_directory(root, cwd)
    bind(task, writable=kind == "delivery")
    command.extend(("--chdir", str(cwd)))
    auth = review / "auth"
    if kind == "delivery":
        bind(binary.with_name("codex-code-mode-host"))
        codex_home = checked(env.get("CODEX_HOME", str(task / "codex-home")))
        if codex_home != task / "codex-home":
            raise ValueError("CODEX_HOME must belong to the current task")
        bind(auth / "codex")
        auth_target = codex_home / "auth.json"
        if auth_target.is_symlink():
            owner_auth = home / ".codex/auth.json"
            if os.readlink(auth_target) != str(owner_auth):
                raise ValueError("Unexpected task authentication link")
            auth_target = owner_auth
        bind(auth / "codex/auth.json", auth_target)
        bind(auth / "gh")
        bind(root / "gitconfig")
        path = checked(root / "task-path").read_text().strip()
        if not path or any(not d.startswith("/") or "\n" in d for d in path.split(":")):
            raise ValueError("task-path must contain absolute directories")
        # Bind individual tools, never the owner's entire .local/bin.
        tool_mounts, tool_links = set(), set()

        def expose_tool(tool, name=None):
            tool = Path(tool)
            real = tool.resolve(strict=True)
            tmp_root = Path("/tmp").resolve()
            if real.is_relative_to(home) or real.is_relative_to("/tmp") or real.is_relative_to(tmp_root):
                source = real
                if name == "npm" and real.name == "npm-cli.js":
                    if real.parent.name != "bin" or real.parent.parent.name != "npm":
                        raise ValueError("Unexpected npm package layout")
                    source = real.parent.parent
                if source not in tool_mounts:
                    bind(source)
                    tool_mounts.add(source)
            # The root mount already preserves unmasked entrypoints. Recreate
            # masked aliases as links so Node resolves npm's package-relative imports.
            if tool != real and (tool.is_relative_to(home) or tool.is_relative_to("/tmp") or tool.is_relative_to(tmp_root)):
                if tool not in tool_links:
                    command.extend(("--symlink", str(real), str(tool)))
                    tool_links.add(tool)

        for name in ("gh", "node", "npm", "multica"):
            tool = shutil.which(name, path=path)
            if not tool:
                raise ValueError("Missing task-path tool: " + name)
            expose_tool(tool, name)
        cli = Path(env.get("MULTICA_CLI_PATH") or shutil.which("multica", path=path))
        expose_tool(cli)
        child_env.update(PATH=path, CODEX_HOME=str(codex_home), GH_CONFIG_DIR=str(auth / "gh"),
                         GIT_CONFIG_GLOBAL=str(root / "gitconfig"), MULTICA_CLI_PATH=str(cli))
        if env.get("MULTICA_TOKEN"):
            child_env["MULTICA_TOKEN"] = env["MULTICA_TOKEN"]
        command.extend(("--", str(binary), *args))
        return command, child_env

    args = reviewer_args(kind, args)
    mirror = checked(home / "data/multica-team-review/mirrors")
    bind(mirror)
    bind(review / "bin/autopilot-review-proof", "/tmp/autopilot-review-proof")
    bind(Path(__file__).resolve().with_name("review-read-tools.py"), "/tmp/autopilot-review-read-tools.py")
    child_env.update(AUTOPILOT_REVIEW_HOME=str(home), AUTOPILOT_REVIEW_MIRRORS=str(mirror),
                     AUTOPILOT_REVIEW_TASK=str(task), GIT_CONFIG_NOSYSTEM="1",
                     GIT_CONFIG_GLOBAL="/dev/null", GIT_OPTIONAL_LOCKS="0")
    mcp_env = {k: v for k, v in child_env.items() if k.startswith("AUTOPILOT_REVIEW_")}
    mcp = {"autopilot_review": {"command": "/usr/bin/python3",
                                "args": ["/tmp/autopilot-review-read-tools.py"], "env": mcp_env}}
    if kind == "codex":
        child_env["CODEX_HOME"] = "/tmp/reviewer-codex"
        command.extend(("--dir", "/tmp/reviewer-codex"))
        bind(auth / "codex/auth.json", "/tmp/reviewer-codex/auth.json")
        config = policy_dir / "config.toml"
        config.write_text('sandbox_mode = "read-only"\napproval_policy = "never"\n'
                          'developer_instructions = "Review through autopilot_review MCP only. '
                          'Never execute candidate code, hooks, workflows or tests."\n'
                          '[features]\nshell_tool = false\nunified_exec = false\n'
                          'hooks = false\nplugins = false\napps = false\n'
                          'code_mode_host = false\nmulti_agent_v2 = false\n'
                          'computer_use = false\nbrowser_use = false\n'
                          '[mcp_servers.autopilot_review]\ncommand = "/usr/bin/python3"\n'
                          'args = ["/tmp/autopilot-review-read-tools.py"]\n'
                          '[mcp_servers.autopilot_review.env]\n' +
                          ''.join(k + ' = ' + json.dumps(v) + '\n' for k, v in mcp_env.items()))
        bind(config, "/tmp/reviewer-codex/config.toml")
        command.extend(("--", str(binary), "-c", 'sandbox_mode="read-only"', "-c",
                        'approval_policy="never"', *args))
    else:
        child_env.update(HOME="/tmp/reviewer-agy", XDG_CONFIG_HOME="/tmp/reviewer-agy/.config")
        bind(auth / "antigravity", "/tmp/reviewer-agy", writable=True)
        config = policy_dir / "mcp_config.json"
        config.write_text(json.dumps({"mcpServers": mcp}))
        bind(config, "/tmp/reviewer-agy/.gemini/config/mcp_config.json")
        settings = json.dumps({
            "permissions": {
                "allow": ["mcp(*)", "read(*)"],
                "deny": ["command(*)", "edit(*)"],
            }
        })
        command.extend(("--", str(binary), "--settings", settings, *args))
    return command, child_env


def main():
    try:
        kind = sys.argv[1]
        if kind not in AGENTS:
            raise ValueError("Unknown public bot runtime")
        with tempfile.TemporaryDirectory(prefix="autopilot-bot-policy-") as directory:
            command, env = plan(kind, sys.argv[2:], os.environ, Path.cwd(), Path(directory))
            return subprocess.call(command, env=env)
    except (ValueError, KeyError, OSError):
        print("Public bot runtime rejected identity, path, dependency or options", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
