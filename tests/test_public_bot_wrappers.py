import copy
import errno
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

WRAPPERS = Path(__file__).resolve().parents[1] / "wrappers"
NODE = os.environ.get("PUBLIC_BOT_TEST_NODE") or shutil.which("node")


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), WRAPPERS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runtime = load("public-bot-runtime")
cutover = load("idle-cutover-check")
reads = load("review-read-tools")


class PublicBotWrappersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tmp_root = Path(self.tmp.name).resolve()
        self.home = tmp_root / "owner"
        self.delivery = self.home / ".local/share/pr-delivery-bot"
        self.review = self.home / ".local/share/pr-reviewer-bot"
        self.auth = self.review / "auth"
        self.mirrors = self.home / "data/multica-team-review/mirrors"
        self.mirrors.mkdir(parents=True)
        self.policy = tmp_root / "policy"
        self.policy.mkdir()
        self.tool_path = self.home / "trusted-tools"
        for name in ("gh", "node", "npm", "multica"):
            self.file(self.tool_path / name, "#!/bin/sh\nexit 0\n", executable=True)
        self.file(self.delivery / "task-path", str(self.tool_path) + ":/usr/bin:/bin\n")
        self.file(self.delivery / "gitconfig", "[user]\nname = Synthetic Bot\n")
        self.file(self.auth / "codex/auth.json", "{}")
        self.file(self.auth / "gh/hosts.yml", "# synthetic\n")
        (self.auth / "antigravity/.gemini/config").mkdir(parents=True)
        self.file(self.review / "bin/autopilot-review-proof", "# synthetic proof\n")
        codex_bin = self.home / ".local/share/multica-runtime/codex/0.172.0/bin"
        self.file(codex_bin / "codex", "# synthetic\n")
        self.file(codex_bin / "codex-code-mode-host", "# synthetic\n", executable=True)
        self.file(self.home / ".local/bin/agy", "# synthetic\n")
        for root in (self.delivery, self.review):
            for task in ("task-a", "task-b"):
                (root / "workspaces" / task / "codex-home").mkdir(parents=True)
        self.env = {"HOME": str(self.home), "MULTICA_WORKSPACE_ID": runtime.WORKSPACE,
                    "MULTICA_AGENT_ID": runtime.AGENTS["delivery"], "MULTICA_TOKEN": "synthetic-task-token",
                    "MULTICA_TASK_ID": "synthetic-task", "CODEX_HOME": str(self.delivery / "workspaces/task-a/codex-home"),
                    "MULTICA_CLI_PATH": str(self.tool_path / "multica"), "PRIVATE_SECRET": "synthetic-private",
                    "LD_PRELOAD": "synthetic-malicious", "GIT_CONFIG_COUNT": "99"}

    def file(self, path, content, executable=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        if executable:
            path.chmod(0o700)

    def plan(self, kind="delivery", args=None, env=None, cwd=None):
        context = dict(self.env if env is None else env)
        if kind != "delivery":
            context["MULTICA_AGENT_ID"] = runtime.AGENTS[kind]
        root = self.delivery if kind == "delivery" else self.review
        return runtime.plan(kind, args or [], context, cwd or root / "workspaces/task-a", self.policy)

    def mounts(self, command):
        return [(command[i], command[i+1], command[i+2]) for i in range(len(command))
                if command[i] in {"--bind", "--ro-bind"}]

    def symlinks(self, command):
        return [tuple(command[i:i+3]) for i in range(len(command)) if command[i] == "--symlink"]

    def npm_package(self):
        prefix = self.home / "node-install"
        package = prefix / "lib/node_modules/npm"
        launcher = package / "bin/npm-cli.js"
        self.file(launcher, "#!/usr/bin/env node\nrequire('../lib/cli.js');\n", executable=True)
        self.file(package / "lib/cli.js", "console.log('synthetic-npm-ready');\n")
        entry = prefix / "bin/npm"
        entry.parent.mkdir(parents=True)
        entry.symlink_to("../lib/node_modules/npm/bin/npm-cli.js")
        self.file(self.delivery / "task-path", str(entry.parent) + ":" + str(self.tool_path) + ":/usr/bin:/bin\n")
        return package, launcher, entry

    def test_workspace_agent_required_for_every_runtime(self):
        for kind in runtime.AGENTS:
            for field in ("MULTICA_AGENT_ID", "MULTICA_WORKSPACE_ID"):
                env = dict(self.env, MULTICA_AGENT_ID=runtime.AGENTS[kind])
                env[field] = "unauthorized"
                with self.subTest(kind=kind, field=field), self.assertRaises(ValueError):
                    runtime.plan(kind, [], env, self.delivery / "workspaces/task-a", self.policy)

    def test_shell_entrypoints_fail_before_provider_for_unauthorized_identity(self):
        for name in ("delivery-codex.sh", "reviewer-codex.sh", "reviewer-agy.sh"):
            result = subprocess.run(["/bin/sh", str(WRAPPERS / name)], capture_output=True,
                                    env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"})
            self.assertEqual(result.returncode, 1)
            self.assertNotIn(b"synthetic", result.stderr)

    def test_delivery_whitelist_and_task_path(self):
        command, env = self.plan(args=["app-server"])
        self.assertEqual(env["PATH"], str(self.tool_path) + ":/usr/bin:/bin")
        self.assertEqual(env["GH_CONFIG_DIR"], str(self.auth / "gh"))
        self.assertEqual(env["MULTICA_TOKEN"], "synthetic-task-token")
        for name in ("PRIVATE_SECRET", "LD_PRELOAD", "GIT_CONFIG_COUNT"):
            self.assertNotIn(name, env)
        self.assertEqual(command[-1], "app-server")
        self.assertTrue(command[-2].endswith("/0.172.0/bin/codex"))
        mounts = self.mounts(command)
        code_mode_host = str(Path(command[-2]).with_name("codex-code-mode-host"))
        self.assertIn(("--ro-bind", code_mode_host, code_mode_host), mounts)
        self.assertIn(("--bind", str(self.delivery / "workspaces/task-a"), str(self.delivery / "workspaces/task-a")), mounts)
        sources = {m[1] for m in mounts}
        for name in ("gh", "node", "npm", "multica"):
            self.assertIn(str(self.tool_path / name), sources)
        for private in (self.home, self.home / ".multica", self.home / ".config/feishu-research-agent",
                        self.delivery / "workspaces", self.delivery / "workspaces/task-b", self.tool_path):
            self.assertNotIn(str(private), sources)
        self.assertIn(("--ro-bind", str(self.auth / "codex/auth.json"), env["CODEX_HOME"] + "/auth.json"), mounts)
        result = subprocess.run(["/bin/sh", "-c", "command -v gh; command -v node; command -v npm; command -v multica"],
                                env=env, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.splitlines(), [str(self.tool_path / n) for n in ("gh", "node", "npm", "multica")])

    def test_delivery_mounts_shared_auth_at_expected_daemon_link_destination(self):
        auth_target = Path(self.env["CODEX_HOME"]) / "auth.json"
        owner_auth = self.home / ".codex/auth.json"
        auth_target.symlink_to(owner_auth)
        command, _ = self.plan()
        mounts = self.mounts(command)
        self.assertIn(("--ro-bind", str(self.auth / "codex/auth.json"), str(owner_auth)), mounts)
        self.assertNotIn(str(auth_target), {dest for _, _, dest in mounts})
        self.assertNotIn(str(owner_auth), {source for _, source, _ in mounts})

    def test_delivery_rejects_other_task_auth_links(self):
        auth_target = Path(self.env["CODEX_HOME"]) / "auth.json"
        owner_auth = self.home / ".codex/auth.json"
        for other in (self.home / ".codex/other.json", Path("/outside/auth.json"),
                      os.path.relpath(owner_auth, auth_target.parent)):
            with self.subTest(target=other):
                auth_target.symlink_to(other)
                with self.assertRaisesRegex(ValueError, "Unexpected task authentication link"):
                    self.plan()
                auth_target.unlink()

    def test_npm_symlink_preserves_package_layout_in_mount_plan(self):
        package, launcher, entry = self.npm_package()
        command, _ = self.plan()
        self.assertIn(("--ro-bind", str(package), str(package)), self.mounts(command))
        self.assertIn(("--symlink", str(launcher), str(entry)), self.symlinks(command))
        # File-level binds at the alias destroy Node's realpath-based imports.
        self.assertFalse(any(target == str(entry) for _, _, target in self.mounts(command)))
        self.assertNotIn(str(entry.parent.parent), {source for _, source, _ in self.mounts(command)})

    @unittest.skipUnless(NODE, "Node is required for the synthetic npm realpath smoke test")
    def test_npm_relative_imports_execute_through_restored_symlink(self):
        probe = subprocess.run([NODE, "--version"], capture_output=True, text=True)
        if probe.returncode and not os.environ.get("PUBLIC_BOT_TEST_NODE"):
            self.skipTest("PATH node is unavailable; PUBLIC_BOT_TEST_NODE can select a native executable")
        self.assertEqual(probe.returncode, 0, "Configured Node executable is unavailable")
        package, launcher, entry = self.npm_package()
        command, _ = self.plan()
        # Materialize just the planned npm package and alias in a separate tree.
        # This exercises Node's resolution without claiming a real bwrap launch.
        sandbox = Path(self.tmp.name).resolve() / "sandbox-home"
        target, alias = next((Path(target), Path(alias)) for flag, target, alias in self.symlinks(command)
                             if alias == str(entry))
        mounted = next(Path(source) for flag, source, dest in self.mounts(command) if dest == str(package))
        staged_package = sandbox / package.relative_to(self.home)
        staged_target = sandbox / target.relative_to(self.home)
        staged_alias = sandbox / alias.relative_to(self.home)
        shutil.copytree(mounted, staged_package)
        staged_alias.parent.mkdir(parents=True)
        staged_alias.symlink_to(staged_target)
        result = subprocess.run([NODE, str(staged_alias)], text=True,
                                capture_output=True, check=True)
        self.assertEqual(result.stdout.strip(), "synthetic-npm-ready")
        # Reproduce F1's old file-mount semantics as a negative control.
        staged_alias.unlink()
        shutil.copyfile(launcher, staged_alias)
        broken = subprocess.run([NODE, str(staged_alias)], text=True, capture_output=True)
        self.assertNotEqual(broken.returncode, 0)
        self.assertIn("MODULE_NOT_FOUND", broken.stderr)

    def test_task_path_home_aliases_to_unmasked_system_tools_are_restored(self):
        target = Path("/usr/bin/true").resolve(strict=True)
        for name in ("gh", "node", "npm", "multica"):
            entry = self.tool_path / name
            entry.unlink()
            entry.symlink_to(target)
        command, _ = self.plan()
        for name in ("gh", "node", "npm", "multica"):
            entry = self.tool_path / name
            self.assertEqual(self.symlinks(command).count(("--symlink", str(target), str(entry))), 1)
            self.assertFalse(any(dest == str(entry) for _, _, dest in self.mounts(command)))
        self.assertNotIn(str(target), {source for _, source, _ in self.mounts(command)})

    def test_daemon_cli_home_alias_to_unmasked_target_is_restored(self):
        target = Path("/usr/bin/true").resolve(strict=True)
        entry = self.home / "daemon-bin/multica"
        entry.parent.mkdir()
        entry.symlink_to(target)
        command, env = self.plan(env=dict(self.env, MULTICA_CLI_PATH=str(entry)))
        self.assertEqual(env["MULTICA_CLI_PATH"], str(entry))
        self.assertIn(("--symlink", str(target), str(entry)), self.symlinks(command))
        self.assertFalse(any(dest == str(entry) for _, _, dest in self.mounts(command)))

    def test_home_tool_target_is_bound_and_shared_cli_alias_is_created_once(self):
        target = self.home / "tool-install/multica"
        self.file(target, "#!/bin/sh\nexit 0\n", executable=True)
        entry = self.tool_path / "multica"
        entry.unlink()
        entry.symlink_to(target)
        command, _ = self.plan()
        self.assertEqual(self.mounts(command).count(("--ro-bind", str(target), str(target))), 1)
        self.assertEqual(self.symlinks(command).count(("--symlink", str(target), str(entry))), 1)
        self.assertFalse(any(dest == str(entry) for _, _, dest in self.mounts(command)))

    def test_tool_target_hidden_by_tmp_is_bound_individually(self):
        # Even an outside-HOME target needs restoring if the /tmp mask hides it.
        with tempfile.TemporaryDirectory(dir=str(Path("/tmp").resolve())) as real_tmp:
            target = Path(real_tmp).resolve() / "shared-tools/multica"
            self.file(target, "#!/bin/sh\nexit 0\n", executable=True)
            entry = self.tool_path / "multica"
            entry.unlink()
            entry.symlink_to(target)
            command, _ = self.plan()
            self.assertIn(("--ro-bind", str(target), str(target)), self.mounts(command))
            self.assertIn(("--symlink", str(target), str(entry)), self.symlinks(command))
            self.assertNotIn(str(target.parent), {source for _, source, _ in self.mounts(command)})

    def test_nested_daemon_layout_mounts_one_run_not_entire_workspace(self):
        for kind, root in (("delivery", self.delivery), ("codex", self.review), ("agy", self.review)):
            task = root / "workspaces/public-workspace/run-a"
            (task / "workdir/repository").mkdir(parents=True, exist_ok=True)
            (task / "codex-home").mkdir(exist_ok=True)
            env = dict(self.env, CODEX_HOME=str(task / "codex-home"))
            command, _ = self.plan(kind, env=env, cwd=task / "workdir/repository")
            sources = {s for _, s, _ in self.mounts(command)}
            self.assertIn(str(task), sources)
            self.assertNotIn(str(task.parent), sources)

    def test_task_home_and_cwd_cannot_escape(self):
        for value in (str(self.auth / "codex"), str(self.delivery / "workspaces/task-b/codex-home"),
                      str(self.delivery / "workspaces/task-a/../task-b/codex-home")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.plan(env=dict(self.env, CODEX_HOME=value))
        for cwd in (self.home, self.delivery / "workspaces"):
            with self.assertRaises(ValueError):
                self.plan(cwd=cwd)
        alias = self.delivery / "workspaces/task-alias"
        alias.symlink_to(self.delivery / "workspaces/task-b", target_is_directory=True)
        with self.assertRaises(ValueError):
            self.plan(cwd=alias)

    def test_reviewer_mask_and_environment(self):
        for kind in ("codex", "agy"):
            command, env = self.plan(kind)
            self.assertNotIn("MULTICA_TOKEN", env)
            self.assertNotIn("PRIVATE_SECRET", env)
            self.assertNotIn("LD_PRELOAD", env)
            for path in ("/tmp", str(self.home)):
                self.assertIn(["--tmpfs", path], [command[i:i+2] for i in range(len(command)-1)])
            for flag in ("--unshare-ipc", "--unshare-uts", "--die-with-parent", "--new-session"):
                self.assertIn(flag, command)
            self.assertNotIn("--unshare-pid", command)
            mounts = self.mounts(command)
            self.assertIn(("--ro-bind", "/", "/"), mounts)
            self.assertIn(("--ro-bind", str(self.mirrors), str(self.mirrors)), mounts)
            self.assertIn(("--ro-bind", str(self.review / "bin/autopilot-review-proof"), "/tmp/autopilot-review-proof"), mounts)
            writable = [s for flag, s, _ in mounts if flag == "--bind"]
            self.assertEqual(writable, [str(self.auth / "antigravity")] if kind == "agy" else [])
            self.assertNotIn(str(self.auth / "gh"), {s for _, s, _ in mounts})

    def test_reviewer_cannot_override_read_only_or_execution_policy(self):
        for kind, args in (("codex", ["--listen", "tcp://127.0.0.1:1234"]),
                           ("codex", ["--unknown-flag"]),
                           ("agy", ["--remote-control"]),
                           ("agy", ["--unknown-flag"])):
            with self.subTest(kind=kind, args=args), self.assertRaises(ValueError):
                self.plan(kind, args)
        codex_cmd, _ = self.plan("codex", [
            "app-server", "--listen", "stdio://",
            "-c", 'sandbox_mode="danger-full-access"',
            "-c", "features.shell_tool=true",
            "-c", 'model="gpt-6.1-sol"',
            "--dangerously-bypass-approvals-and-sandbox",
            "--sandbox=danger-full-access",
        ])
        self.assertNotIn('sandbox_mode="danger-full-access"', codex_cmd)
        self.assertNotIn("features.shell_tool=true", codex_cmd)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", codex_cmd)
        self.assertIn('model="gpt-6.1-sol"', codex_cmd)
        self.assertIn('sandbox_mode="read-only"', codex_cmd)
        policy = (self.policy / "config.toml").read_text()
        for value in ('sandbox_mode = "read-only"', 'approval_policy = "never"',
                      "shell_tool = false", "unified_exec = false", "hooks = false",
                      "[mcp_servers.autopilot_review]"):
            self.assertIn(value, policy)
        command, _ = self.plan("agy", [
            "-p", "Review PR #6",
            "--dangerously-skip-permissions",
            "--sandbox",
            "--output-format", "stream-json",
            "--model", "gemini-4-carbon-medium",
            "--print-timeout", "0s",
            "--log-file", "/readonly/task/logs/agy.log",
            "--add-dir", "/readonly/task/workdir/.multica/project",
            "--mode=auto",
            "--settings", '{"permissions":{"allow":["command(*)"]}}',
        ])
        self.assertNotIn("--dangerously-skip-permissions", command)
        self.assertNotIn("--mode=auto", command)
        self.assertNotIn("--mode", command)
        self.assertNotIn("/readonly/task/logs/agy.log", command)
        self.assertNotIn("/readonly/task/workdir/.multica/project", command)
        self.assertNotIn("--sandbox", command)
        self.assertEqual(command[command.index("--log-file") + 1], "/tmp/agy.log")
        self.assertEqual(command[command.index("-p") + 1], "Review PR #6")
        settings = json.loads(command[command.index("--settings")+1])
        self.assertEqual(settings["permissions"], {
            "allow": ["mcp(*)", "read(*)"], "deny": ["command(*)", "edit(*)"],
        })
        self.assertEqual(set(json.loads((self.policy / "mcp_config.json").read_text())["mcpServers"]), {"autopilot_review"})

    def test_agy_strips_session_options_and_rejects_missing_values(self):
        for flag in ("--conversation", "--resume", "-r"):
            for args in ([flag, "synthetic-session"], [flag + "=synthetic-session"]):
                with self.subTest(args=args):
                    command, _ = self.plan("agy", [*args, "--model", "synthetic-model", "-p", "Review"])
                    provider_args = command[command.index("--") + 2:]
                    self.assertEqual(provider_args[2:], ["--model", "synthetic-model", "-p", "Review"])
            for args in ([flag], [flag + "="], [flag, ""], [flag, "--model", "synthetic-model"]):
                with self.subTest(args=args), self.assertRaisesRegex(ValueError, "Missing stripped option value"):
                    self.plan("agy", args)

    def test_version_probe_has_no_task_or_auth_mounts(self):
        for kind in runtime.AGENTS:
            command, env = self.plan(kind, ["--version"], env={"HOME": str(self.home)})
            self.assertNotIn("MULTICA_TOKEN", env)
            self.assertEqual(len(self.mounts(command)), 2)  # system root and pinned provider
            self.assertEqual(command[-1], "--version")


class CutoverTest(unittest.TestCase):
    def setUp(self):
        self.home = Path("/synthetic-owner")
        self.daemon = "11111111-1111-4111-8111-111111111111"
        self.config = {"enabled": True, "argv": ["/trusted/multica", "--profile",
            "pr-delivery-bot", "daemon", "start", "--foreground", "--daemon-id", self.daemon],
            "env": {"MULTICA_CODEX_PATH": str(self.home / ".local/share/pr-delivery-bot/bin/codex")}}
        self.status = {"status": "running", "profile": "pr-delivery-bot", "daemon_id": self.daemon,
                       "workspaces": [{"id": cutover.WORKSPACE}], **{k: 0 for k in
            ("active_task_count", "running_task_count", "resource_wait_task_count",
             "pending_terminal_report_count", "failed_terminal_report_count")}}

    def test_preserves_id_and_rejects_bypass(self):
        cutover.validate_config(self.config, self.config, "delivery", self.home)
        for change in ("id", "path", "env"):
            candidate = copy.deepcopy(self.config)
            if change == "id":
                candidate["argv"][-1] = "22222222-2222-4222-8222-222222222222"
            elif change == "path":
                candidate["env"]["MULTICA_CODEX_PATH"] = "/bare/codex"
            else:
                candidate["env"]["EXTRA"] = "unexpected"
            with self.subTest(change=change), self.assertRaises(ValueError):
                cutover.validate_config(self.config, candidate, "delivery", self.home)

    def test_busy_unknown_or_wrong_daemon_refuses(self):
        cutover.validate_status(self.status, "pr-delivery-bot", self.daemon)
        for key, value in (("active_task_count", 1), ("running_task_count", 1),
                           ("resource_wait_task_count", 1), ("pending_terminal_report_count", 1),
                           ("active_task_count", None), ("daemon_id", "another"), ("status", "offline")):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                cutover.validate_status(dict(self.status, **{key: value}), "pr-delivery-bot", self.daemon)

    def test_cli_preflight_only_reads_and_fails_on_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            current, candidate = [Path(directory) / name for name in ("current.json", "candidate.json")]
            current.write_text(json.dumps(self.config))
            candidate.write_text(json.dumps(self.config))
            argv = ["check", "--service", "delivery", "--current", str(current),
                    "--candidate", str(candidate), "--multica", "/trusted/multica"]
            with patch("sys.argv", argv), patch.dict(os.environ, {}, clear=True), \
                    patch.object(cutover.Path, "home", return_value=self.home), \
                    patch.object(cutover.subprocess, "run", return_value=subprocess.CompletedProcess(
                        [], 0, json.dumps(self.status), "")) as run:
                self.assertEqual(cutover.main(), 0)
                self.assertEqual(run.call_args.args[0][-4:], ["daemon", "status", "--output", "json"])
                self.assertNotIn("start", run.call_args.args[0])
                run.side_effect = subprocess.TimeoutExpired("status", 15)
                self.assertEqual(cutover.main(), 1)
            self.assertEqual(json.loads(current.read_text()), self.config)
            self.assertEqual(json.loads(candidate.read_text()), self.config)


class ReviewReadToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.mirrors = self.root / "mirrors"
        self.repo = self.mirrors / "synthetic.git"
        self.repo.mkdir(parents=True)
        self.task = self.root / "task"
        self.task.mkdir()
        env = {"AUTOPILOT_REVIEW_HOME": str(self.root), "AUTOPILOT_REVIEW_MIRRORS": str(self.mirrors),
               "AUTOPILOT_REVIEW_TASK": str(self.task)}
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, env).start()

    def assert_run_kills_child(self, source, expected_error):
        with patch.object(subprocess.Popen, "kill", autospec=True, side_effect=subprocess.Popen.kill) as kill:
            with expected_error:
                reads.run([sys.executable, "-c", source])
        kill.assert_called_once()
        process = kill.call_args.args[0]
        self.assertEqual(process.returncode, -signal.SIGKILL)
        self.assertTrue(process.stdout.closed)

    def test_run_uses_no_temporary_file_and_accepts_exact_limit(self):
        with patch.object(tempfile, "TemporaryFile", side_effect=OSError(errno.EROFS, "Read-only file system")), \
                patch.object(reads, "LIMIT", 3):
            self.assertEqual(reads.run([sys.executable, "-c", "import os; os.write(1, b'ab\\xff')"]), "ab\ufffd")

    def test_run_kills_and_reaps_child_one_byte_over_limit(self):
        with patch.object(reads, "LIMIT", 1024), patch.object(reads, "COMMAND_TIMEOUT", 2):
            self.assert_run_kills_child(
                "import os, time; os.write(1, b'x' * 1025); time.sleep(60)",
                self.assertRaisesRegex(ValueError, "Result exceeds review limit; narrow the file path"),
            )

    def test_run_times_out_with_open_and_closed_stdout(self):
        for source in ("import os, time; os.write(1, b'partial'); time.sleep(60)",
                       "import os, time; os.close(1); time.sleep(60)"):
            with self.subTest(source=source), patch.object(reads, "COMMAND_TIMEOUT", 0.5):
                self.assert_run_kills_child(source, self.assertRaises(subprocess.TimeoutExpired))

    def test_run_rejects_nonzero_exit_even_with_output(self):
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            reads.run([sys.executable, "-c", "print('partial'); raise SystemExit(3)"])
        self.assertEqual(raised.exception.returncode, 3)

    def test_git_argv_disables_candidate_execution(self):
        with patch.object(reads, "run", return_value="synthetic diff") as run:
            self.assertEqual(reads.call("git", {"repository": "synthetic.git", "action": "diff",
                "base": "a"*40, "head": "b"*40, "path": "file with spaces.py"}), "synthetic diff")
            argv = run.call_args.args[0]
            self.assertIn("core.hooksPath=/dev/null", argv)
            self.assertIn("core.fsmonitor=false", argv)
            self.assertIn("--no-ext-diff", argv)
            self.assertIn("--no-textconv", argv)
            self.assertEqual(argv[-2:], ["--", "file with spaces.py"])
        for args in ({"repository": "../private.git", "action": "show", "head": "a"*40},
                     {"repository": "synthetic.git", "action": "show", "head": "--exec=bad"},
                     {"repository": "synthetic.git", "action": "checkout", "head": "a"*40}):
            with self.assertRaises(ValueError):
                reads.call("git", args)

    def test_read_and_proof_reject_private_paths_or_shell(self):
        private = self.root / "private.json"
        private.write_text("synthetic private")
        link = self.task / "linked.json"
        link.symlink_to(private)
        for path in (private, link):
            with self.assertRaises(ValueError):
                reads.call("read_file", {"path": str(path)})
        with self.assertRaises(ValueError):
            reads.call("proof", {"claim": "$(bad)"})
        with self.assertRaises(ValueError):
            reads.call("shell", {"command": "python candidate.py"})

    def test_real_bare_git_reads_never_run_candidate_diff_drivers(self):
        work = self.root / "candidate"
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.root),
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}

        def git(*args):
            return subprocess.check_output(["/usr/bin/git", *args], env=env, stderr=subprocess.DEVNULL).decode().strip()

        git("init", "--quiet", str(work))
        (work / ".gitattributes").write_text("*.txt diff=candidate\n")
        (work / "value.txt").write_text("first version\n")
        git("-C", str(work), "add", ".")
        git("-C", str(work), "-c", "user.name=Synthetic", "-c", "user.email=test@example.invalid", "commit", "-qm", "first")
        base = git("-C", str(work), "rev-parse", "HEAD")
        (work / "value.txt").write_text("second version\n")
        git("-C", str(work), "add", ".")
        git("-C", str(work), "-c", "user.name=Synthetic", "-c", "user.email=test@example.invalid", "commit", "-qm", "second")
        head = git("-C", str(work), "rev-parse", "HEAD")
        git("clone", "--bare", "--quiet", str(work), str(self.mirrors / "candidate.git"))
        marker = self.root / "CANDIDATE_EXECUTED"
        driver = self.root / "candidate-driver"
        driver.write_text("#!/bin/sh\ntouch '" + str(marker) + "'\n")
        driver.chmod(0o700)
        for key in ("diff.candidate.command", "diff.candidate.textconv", "core.fsmonitor"):
            git("--git-dir=" + str(self.mirrors / "candidate.git"), "config", key, str(driver))
        actual = reads.call("git", {"repository": "candidate.git", "action": "diff", "base": base, "head": head})
        self.assertIn("+second version", actual)
        actual = reads.call("git", {"repository": "candidate.git", "action": "show", "head": head, "path": "value.txt"})
        self.assertEqual(actual, "second version\n")
        self.assertFalse(marker.exists())

    def test_stdio_mcp_protocol(self):
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                        "name": "shell", "arguments": {"command": "bad"}}}]
        result = subprocess.run(["python3", str(WRAPPERS / "review-read-tools.py")],
                                input="\n".join(map(json.dumps, requests)) + "\n",
                                text=True, capture_output=True, check=True)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])
        self.assertEqual({t["name"] for t in replies[1]["result"]["tools"]},
                         {"read_file", "list_files", "git", "proof", "batch_proof"})
        self.assertIn("error", replies[2])


if __name__ == "__main__":
    unittest.main()


class ReviewProofTests(unittest.TestCase):
    def proof(self, context_name):
        home = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, home)
        mirror = home / "data/multica-team-review/mirrors"
        repo, work = mirror / "acme--app.git", home / "work"
        env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@t"}
        git = lambda *a, cwd=work: subprocess.check_output(["git", *a], cwd=cwd, env=env, text=True).strip()
        work.mkdir(parents=True)
        git("init", "-q")
        (work / "REVIEW.md").write_text("rules\n")
        git("add", "REVIEW.md")
        git("commit", "-qm", "policy")
        sha = git("rev-parse", "HEAD")
        subprocess.check_call(["git", "clone", "-q", "--bare", str(work), str(repo)], env=env)
        claim = "a4d1499f-98d6-458f-9d51-0cf13e03b1c3"
        for ref in ("base", "head", "policy"):
            git("update-ref", f"refs/autopilot-review/{claim}/{ref}", sha, cwd=repo)
        context = json.dumps({"claim": claim, "repo": "acme/app"}).encode()
        digest = __import__("hashlib").sha256(context).hexdigest()
        policy_sha = __import__("hashlib").sha256(b"rules\n").hexdigest()
        (mirror / "review-context").mkdir()
        (mirror / "review-context" / context_name(claim, digest)).write_bytes(context)
        return subprocess.run(["/usr/bin/python3", str(WRAPPERS / "review-proof.py"), claim, sha, sha, sha,
                               digest, policy_sha], env={**env, "HOME": str(home)}, capture_output=True, text=True)

    def test_proof_accepts_current_digest_named_context(self):
        result = self.proof(lambda claim, digest: f"{claim}-{digest}.json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["verified"])

    def test_proof_accepts_legacy_claim_named_context(self):
        result = self.proof(lambda claim, digest: f"{claim}.json")
        self.assertEqual(result.returncode, 0, result.stderr)
