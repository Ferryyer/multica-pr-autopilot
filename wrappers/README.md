These are deployable public bot wrappers, not a snapshot of private host state.
Install the three shell entrypoints **and** `public-bot-runtime.py` together in
their dedicated bot `bin/` directories. Reviewers also require
`review-read-tools.py` beside the runtime helper and the existing trusted
`autopilot-review-proof` helper. Keep deployed code and `task-path` outside task
write mounts. Never replace them while either bot has active work.

| Repository source | Installed entrypoint |
| --- | --- |
| `delivery-codex.sh` | `pr-delivery-bot/bin/codex` |
| `reviewer-codex.sh` | `pr-reviewer-bot/bin/codex` |
| `reviewer-agy.sh` | `pr-reviewer-bot/bin/agy` |

Paths above are relative to `$HOME/.local/share/`. Preserve executable mode on
the entrypoints; the adjacent Python helpers are invoked by `/usr/bin/python3`.

Delivery runs the fixed `0.172.0/bin/codex` through a workspace/agent guard and
mounts its sibling `codex-code-mode-host` read-only. The daemon must supply a
canonical task `CODEX_HOME` beside `workdir`, under this bot's `workspaces/`.
Legacy direct `workspaces/<task>` launches are supported. The wrapper mounts the
shared bot `auth.json` read-only at the task's auth path. If Multica created an
auth symlink, the wrapper accepts only the exact absolute `$HOME/.codex/auth.json`
destination and mounts the shared credential there inside the masked HOME.
`task-path` must contain absolute directories providing `gh`, `node`,
`npm`, and `multica`. Tools under the masked HOME are rebound individually;
the npm package directory is also rebound when npm uses `bin/npm-cli.js`.
Masked tool entrypoints are recreated as symlinks to their canonical targets,
including links to shared tools outside HOME. They are not replaced with file
mounts: Node must resolve the npm launcher back into its package for relative
imports to work. Targets hidden by HOME or `/tmp` are mounted read-only before
their entry links are restored; unmasked targets use the existing root mount.
Keep npm's dependencies in that package and use a standalone Node executable.
`MULTICA_CLI_PATH` retains the daemon-selected CLI. Git uses the dedicated
bot's `gitconfig` and `auth/gh`, never the owner's GitHub configuration.

All entrypoints hide the owner's HOME and host `/tmp`, isolate IPC/UTS (matching
`reviewer-claude.py`, as container-masked `/proc` blocks unprivileged `--unshare-pid`
procfs mounts on container pods),
mount the system read-only, and fail if bubblewrap or a required path is
unavailable. A version-only probe uses the same isolation with no auth or task
mounts. Task paths and auth paths must be real directories, not symlink aliases.
Reviewer mounts expose only the current task, mirror tree, trusted helpers,
and the matching provider's auth. Environment inheritance is an allowlist;
`MULTICA_TOKEN`, other provider credentials, `LD_*`, and ambient Git overrides
are absent. Delivery retains only its injected task token for authorized CLI
writes. The token is never logged.

Codex reviewers use read-only sandbox mode and never request approvals. Shell
and unified execution, hooks and plugins are disabled. Antigravity uses the
outer bubblewrap isolation with `mcp(*)` and `read(*)` allowed and `command(*)`
and `edit(*)` denied by its settings. The wrapper omits the inner `--sandbox`
and strips `--conversation`, `--resume` and `-r` so each claim starts a fresh
session. Policy/root/settings overrides are rejected at the wrapper boundary.
Only stdio transports and a small list of model/format options are accepted.
Put literal CLI prompts after `--`. Update the allowlist with tests if a future
daemon requires a new safe transport argument.

To retain static review access without a general shell, the wrappers configure
one trusted `autopilot_review` stdio MCP server. It reads task context and pinned
bare Git objects, and invokes only the existing trusted proof helper. Git
operations disable hooks, fsmonitor, external diffs and textconv. Tool input
cannot name an executable or a raw Git option. The server reads Git and proof
output through a pipe without temporary files. It kills and reaps the child if
output exceeds 2,000,000 bytes or if reading and waiting for exit takes longer
than 10 seconds. Reviewers use its `list_files`, `read_file`, `git` and
`proof` tools to inspect candidate code, tests and workflows statically.
The read-only Antigravity overlay at `.gemini/config/mcp_config.json` limits
Antigravity to the trusted MCP server. Antigravity's login/state directory
supports token refresh, matching the existing Claude wrapper's auth treatment.

`services.example.json` is a container of two **disabled** templates, not a
file to drop verbatim into your service supervisor. Expand `/OWNER_HOME` and the trusted
CLI path locally. Copy each existing daemon ID; never generate a replacement.
For an existing service, derive its candidate by changing only
`MULTICA_CODEX_PATH`, `MULTICA_ANTIGRAVITY_PATH` and removal of shared daemon
`CODEX_HOME`, preserving argv (including `--daemon-id`) and all other fields.
Both provider paths must name wrappers, never the naked provider executable.
Do not copy auth, profile JSON, logs or state databases into this repository.

Human cutover window (not performed by this issue):

1. Pause new dispatch to both affected bots and let queued/dispatched/running
   work and terminal reports drain. Check the workspace task view as well as
   local daemon status. A one-time idle observation is not a dispatch lock.
2. Prepare private backups, staged wrapper files and candidate service JSON
   outside active task workspaces. Preserve the original daemon IDs and service
   fields. Do not replace live wrappers or shared auth yet.
3. From the owner's host terminal, outside a managed task, run for **each** bot:

   ```sh
   python3 wrappers/idle-cutover-check.py \
     --service delivery \
     --current /PRIVATE/current-delivery.json \
     --candidate /PRIVATE/candidate-delivery.json \
     --multica /ABSOLUTE/TRUSTED/multica
   ```

   Use `--service reviewer` for the other service. This invokes the documented
   `daemon status --output json` in the selected profile, with a 15-second
   timeout. Missing/unknown counts, pending/failed reports, identity mismatch,
   a busy daemon or a naked provider path block the check. It prints no status
   payload or credentials and performs no deployment or restart.
4. With dispatch still paused, disable each old service, confirm its exact PID
   has exited, then atomically install the staged wrappers and matching service
   JSON. Validate the service manifest, re-enable, and check its same daemon ID.
   Keep backups available for rollback under the same paused/idle conditions.
5. Before resuming dispatch, run isolated acceptance tasks: unauthorized IDs
   must fail; owner `.multica` and Feishu private paths must be unreadable;
   delivery must resolve all four tools and use its task-only state; each
   reviewer must reach the MCP tools and deny arbitrary commands/edits. Verify
   provider app-server/ACP initialization and tool policies with the installed
   provider versions, then restore dispatch. Do not use a real PR's candidate
   tests as a smoke test.

Repository verification uses synthetic HOME/auth/task trees and bare Git data.
The npm regression test also runs a synthetic launcher with Node after
materializing its planned package mount and symlink. Set `PUBLIC_BOT_TEST_NODE`
to a native Node executable when PATH supplies a host service launcher that is
unavailable in the test environment. The execution test skips if PATH Node is
unavailable; mount-plan and cross-directory link assertions still run.
Unit tests do not establish that the host permits bubblewrap namespaces or
that a particular provider release honors app-server/ACP policies. These are
explicit live acceptance checks for the human window; no service is restarted
by this repository's tests or preflight.
