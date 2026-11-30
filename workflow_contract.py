#!/usr/bin/env python3
"""Read-only workflow audit by default; explicitly confirmed, snapshotted sync.

Uses only the authenticated Multica CLI. Identity/bindings come from the private
controller config, never from a second set of public agent IDs or credentials.
"""
import argparse
from copy import deepcopy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

SPEC = Path(__file__).with_name("templates") / "workflow-spec.json"


class ContractError(RuntimeError):
    pass


def digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def step_map(workflow):
    steps = workflow["steps"]
    result = {s["status_key"]: s for s in steps}
    if len(result) != len(steps):
        raise ContractError("duplicate workflow status_key")
    return result


def desired_workflow(current, spec):
    """Patch the workflow description and development/delivery step contracts."""
    if spec["version"] != 1:
        raise ContractError("unsupported spec version")
    desired = deepcopy(current)
    if "workflow_description" in spec:
        description = spec["workflow_description"]
        if not isinstance(description, str) or not 1 <= len(description) <= 180:
            raise ContractError("workflow_description must be a string of 1 to 180 characters")
        desired["description"] = description
    steps = step_map(desired)
    missing = set(spec["required_steps"]) - steps.keys()
    if missing:
        raise ContractError("missing required steps: " + ", ".join(sorted(missing)))
    dev = spec["development"]
    for key in [dev["required"], *dev["optional"]]:
        if key in steps:
            steps[key]["next_status_key"] = dev["next_status_key"]
            # Multica normalizes instructions to "" on steps with handler.type == "none".
            if (steps[key].get("handler") or {}).get("type") != "none":
                steps[key]["instructions"] = dev["instructions"]
    delivery = spec["delivery"]
    step = steps[delivery["status_key"]]
    step["instructions"] = delivery["instructions"]
    for key in delivery["remove"]:
        step.pop(key, None)
    # The review handoff is a controller invariant, not something to auto-repair.
    review = spec["review"]
    if steps[review["status_key"]].get("next_status_key") != review["next_status_key"]:
        raise ContractError("review next_status_key drift; requires separate binding repair")
    return desired


def differences(current, desired):
    result = []
    if current.get("description") != desired.get("description"):
        result.append({"status_key": None, "field": "workflow_description",
                       "actual": current.get("description"), "expected": desired.get("description"),
                       "remove": "description" not in desired})
    before = step_map(current)
    for key, step in step_map(desired).items():
        for field in sorted(before[key].keys() | step.keys()):
            # Missing and null are distinct: the delivery pointer must be absent.
            if (field in before[key]) != (field in step) or before[key].get(field) != step.get(field):
                old, new = before[key].get(field), step.get(field)
                if field == "instructions":
                    old, new = digest(old), digest(new)
                result.append({"status_key": key, "field": field,
                               "actual": old, "expected": new,
                               "remove": field not in step})
    return result


def binding_errors(workflow, resources, policy, project):
    """Mirror TeamReview.project_binding's gate, without creating a state DB."""
    steps = step_map(workflow)
    human_handlers = [{"type": "none"}]
    if policy.get("owner"):
        human_handlers.append({"type": "member", "id": policy["owner"]})
    errors = []
    if workflow["id"] != policy["workflow"]:
        errors.append("workflow_id")
    delivery = steps.get(policy.get("delivery_status", "in_progress"), {})
    if project.get("recover_missing_handoff") and delivery.get("handler") != {
            "type": "agent", "id": project["developer"]}:
        errors.append("delivery_handler")
    pass_target = (policy.get("merge_review") or {}).get("status") or policy["pass_status"]
    review = steps.get("in_review", {})
    if review.get("handler") != {"type": "agent", "id": policy["reviewer"]}:
        errors.append("review_handler")
    if review.get("next_status_key") != pass_target:
        errors.append("review_next_status_key")
    if policy.get("merge_review") and steps.get(pass_target, {}).get("handler") != {"type": "none"}:
        errors.append("merge_review_handler")
    if steps.get(policy["pass_status"], {}).get("handler") not in human_handlers:
        errors.append("acceptance_handler")
    repos = [r["resource_ref"] for r in resources if r["resource_type"] == "github_repo"]
    if (len(repos) != 1 or repos[0].get("url") != "https://github.com/" + project["repository"]
            or repos[0].get("ref") != project["branch"]):
        errors.append("repository_or_ref")
    return errors


class Multica:
    def __init__(self, config):
        executable = os.environ.get("MULTICA_CLI_PATH")
        if not executable:
            raise ContractError("MULTICA_CLI_PATH must identify the runtime CLI")
        self.base = [executable, "--profile", config["profile"],
                     "--workspace-id", config["workspace_id"]]

    def __call__(self, *args):
        proc = subprocess.run([*self.base, *args, "--output", "json"],
                              capture_output=True, text=True, timeout=45)
        if proc.returncode:
            # CLI error bodies may include private server context; do not echo them.
            raise ContractError("Multica command failed: " + " ".join(args[:3]) +
                                f" (exit {proc.returncode}); check access/CLI capabilities")
        return json.loads(proc.stdout)


def inspect_live(cli, config, project_id, spec):
    policy = config["team_review"]
    pass_target = (policy.get("merge_review") or {}).get("status") or policy["pass_status"]
    if pass_target != spec["review"]["next_status_key"] or policy.get(
            "delivery_status", "in_progress") != spec["delivery"]["status_key"]:
        raise ContractError("controller status policy does not match this contract")
    if project_id not in policy["projects"]:
        raise ContractError("active project must already exist in controller policy")
    current = cli("workflow", "get", policy["workflow"])
    desired = desired_workflow(current, spec)
    # The workflow's binding inventory avoids active-only project listings and
    # works with older CLIs that lack `project list --archived`. Read each ID
    # directly, including configured legacy projects now on another workflow.
    bound = current.get("project_ids")
    if not isinstance(bound, list) or any(not isinstance(pid, str) for pid in bound):
        raise ContractError("workflow project_ids inventory unavailable; cannot audit archived bindings")
    if project_id not in bound:
        raise ContractError("active project missing from workflow binding inventory")
    inventory = {}
    for pid in sorted(set(bound) | policy["projects"].keys()):
        project = cli("project", "get", pid)
        if project["id"] != pid:
            raise ContractError("project identity mismatch during inventory read")
        inventory[pid] = project
    errors, archived_bindings, bindings = [], [], []
    for pid, project in sorted(inventory.items()):
        effective = cli("project", "workflow", "get", pid)["workflow"]
        if effective["id"] != policy["workflow"] and pid not in policy["projects"]:
            continue
        resources = cli("project", "resource", "list", pid)
        record = {"project": project, "workflow": effective, "resources": resources}
        bindings.append(record)
        configured = pid in policy["projects"]
        found = binding_errors(effective, resources, policy, policy["projects"][pid]) if configured else []
        if project.get("archived_at"):
            archived_bindings.append({"id": pid, "workflow_id": effective["id"],
                                      "configured": configured, "binding_errors": found,
                                      "repositories": [r["resource_ref"] for r in resources
                                                       if r["resource_type"] == "github_repo"]})
            if pid == project_id:
                errors.append({"project": pid, "fields": ["active_project_is_archived"]})
        elif not configured:
            errors.append({"project": pid, "fields": ["unconfigured_project_shares_workflow"]})
        elif found:
            errors.append({"project": pid, "fields": found})
        if effective["id"] == policy["workflow"] and effective != current:
            raise ContractError("workflow changed during audit; run --check again")
    steps = step_map(current)
    dev = spec["development"]
    stripped = [key for key in [dev["required"], *dev["optional"]]
                if key in steps and (steps[key].get("handler") or {}).get("type") == "none"]
    observations = {
        "builtin_in_progress_present": "in_progress" in steps,
        "server_strips_instructions": stripped,
        "instruction_summary_field": "workflow_description" if stripped and "workflow_description" in spec else None,
    }
    report = {"workflow": current["id"], "drift": differences(current, desired),
              "binding_errors": errors, "archived_projects": archived_bindings,
              "step_observations": observations}
    # Confirmation is bound to exact workflow AND bindings/controller policy.
    state = {"workspace_id": config["workspace_id"], "profile": config["profile"],
             "active_project": project_id, "policy": policy, "bindings": bindings,
             "before": current, "after": desired}
    report["plan_sha256"] = digest(state)
    return report, state


# Only fields accepted by workflow create/update; preserve every writable step field.
STEP_FIELDS = {"status_key", "handler", "instructions", "next_status_key", "back_status_key"}


def write_steps(workflow):
    # Unknown fields must not be silently dropped from a whole-workflow update.
    ignored = {"id", "workflow_id", "position", "created_at", "updated_at"}
    result = []
    for step in workflow["steps"]:
        if set(step) - STEP_FIELDS - ignored:
            raise ContractError("unknown workflow step fields; update tool before applying")
        result.append({key: value for key, value in step.items() if key in STEP_FIELDS})
    return result


def save_json(path, value):
    fd, name = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def in_checkout(root):
    home = Path.home().resolve()
    parents = []
    for parent in [root, *root.parents]:
        parents.append(parent)
        if parent == home:
            break
    return any((parent / ".git").exists() for parent in parents)


def private_backup_root(root):
    root = root.expanduser().absolute()
    if any(parent.is_symlink() for parent in [root, *root.parents]):
        raise ContractError("backup directory must not use symlinks")
    if in_checkout(root):
        raise ContractError("backup directory must be outside every Git checkout")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ContractError("backup directory must be owned by you with mode 0700")
    return root


def private_backup_dir(root, plan_sha256):
    for path in root.glob("workflow-*/outcome.json"):
        previous = json.loads(path.read_text())
        if previous.get("state") == "unknown":
            raise ContractError(f"prior write is unconfirmed: {path.parent}; reconcile before applying again")
    return Path(tempfile.mkdtemp(prefix="workflow-", dir=root))


def apply(cli, config, project_id, spec, plan_sha256, backup_dir):
    previous_umask = os.umask(0o077)
    try:
        root = private_backup_root(backup_dir)
        # Serialize invocations sharing the private backup root, including intent checks.
        with (root / ".apply.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ContractError("another workflow apply holds the backup lock") from exc
            return apply_locked(cli, config, project_id, spec, plan_sha256, root)
    finally:
        os.umask(previous_umask)


def apply_locked(cli, config, project_id, spec, plan_sha256, backup_dir):
    report, state = inspect_live(cli, config, project_id, spec)
    if report["binding_errors"]:
        raise ContractError("binding drift blocks apply; repair bindings separately")
    if plan_sha256 != report["plan_sha256"]:
        raise ContractError("plan changed or confirmation missing; run --check and review again")
    if not report["drift"]:
        return {**report, "applied": False}
    before, desired = state["before"], state["after"]
    steps, rollback = write_steps(desired), write_steps(before)
    previous_umask = os.umask(0o077)
    try:
        backup = private_backup_dir(backup_dir, plan_sha256)
        save_json(backup / "snapshot.json", {"plan_sha256": plan_sha256, **state})
        save_json(backup / "rollback-steps.json", rollback)
        save_json(backup / "rollback-workflow.json", {"description": before.get("description"), "steps": rollback})
        save_json(backup / "desired-steps.json", steps)
        # Persist uncertain intent BEFORE the outbound write. Never retry it here.
        save_json(backup / "outcome.json", {"state": "unknown", "plan_sha256": plan_sha256})
        latest, _ = inspect_live(cli, config, project_id, spec)
        if latest["plan_sha256"] != plan_sha256:
            save_json(backup / "outcome.json", {"state": "aborted_before_write"})
            raise ContractError("live state changed before write; no update issued")
        args = ["workflow", "update", before["id"]]
        if before.get("description") != desired.get("description"):
            args.extend(["--description", desired["description"]])
        if any(item["status_key"] is not None for item in report["drift"]):
            args.extend(["--steps-file", str(backup / "desired-steps.json")])
        try:
            cli(*args)
            verified, after = inspect_live(cli, config, project_id, spec)
            if (verified["drift"] or verified["binding_errors"]
                    or after["before"].get("description") != desired.get("description")
                    or write_steps(after["before"]) != steps):
                raise ContractError("readback differs from approved workflow")
        except Exception as exc:
            raise ContractError(f"apply unconfirmed; inspect private snapshot {backup}; do not replay") from exc
        save_json(backup / "outcome.json", {"state": "verified", "plan_sha256": plan_sha256})
    finally:
        os.umask(previous_umask)
    return {**verified, "applied": True, "backup": str(backup)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="read only; exit 1 for drift, 2 for errors")
    mode.add_argument("--apply", action="store_true", help="requires explicit confirmation of an audited plan")
    parser.add_argument("--config", type=Path, required=True, help="private controller configuration JSON")
    parser.add_argument("--project", required=True, help="already bound active monorepo project UUID")
    parser.add_argument("--confirm-plan", help="exact plan_sha256 from a reviewed --check")
    parser.add_argument("--backup-dir", type=Path, help="private 0700 directory outside Git (required for apply)")
    args = parser.parse_args(argv)
    if args.apply and (not args.confirm_plan or not args.backup_dir):
        parser.error("--apply requires --confirm-plan and --backup-dir")
    try:
        config = json.loads(args.config.read_text())
        spec = json.loads(SPEC.read_text())
        cli = Multica(config)
        if args.check:
            report, _ = inspect_live(cli, config, args.project, spec)
            code = 2 if report["binding_errors"] else int(bool(report["drift"]))
        else:
            report = apply(cli, config, args.project, spec, args.confirm_plan, args.backup_dir)
            code = 0
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return code
    except (ContractError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        # Do not print arbitrary config/CLI payloads (which can contain secrets).
        message = str(exc) if isinstance(exc, ContractError) else type(exc).__name__
        print(json.dumps({"error": message}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
