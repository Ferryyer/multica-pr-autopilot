"""Synthetic workflow/binding fixtures; never touch a live workspace."""
from contextlib import redirect_stdout, redirect_stderr
from copy import deepcopy
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from team_review import TeamReview

ROOT = Path(__file__).resolve().parents[1]
loader = importlib.util.spec_from_file_location("workflow_contract", ROOT / "workflow_contract.py")
contract = importlib.util.module_from_spec(loader)
loader.loader.exec_module(contract)
SPEC = json.loads((ROOT / "templates/workflow-spec.json").read_text())
PROJECT = "synthetic-monorepo"
ARCHIVED = "synthetic-archived-project"


class FakeCLI:
    def __init__(self, builtin=False):
        self.calls, self.writes = [], []
        self.workflow = {"id": "synthetic-workflow", "name": "Synthetic PR delivery",
                         "description": "Synthetic previous description", "project_ids": [PROJECT, ARCHIVED], "steps": [
            {"status_key": "todo", "handler": {"type": "none"}, "instructions": ""},
            {"status_key": "unstarted_2", "handler": {"type": "creator"}, "instructions": ""},
            {"status_key": "started_3", "handler": {"type": "agent", "id": "synthetic-developer"},
             "instructions": "old delivery instruction", "next_status_key": "in_review", "back_status_key": "unstarted_2"},
            {"status_key": "in_review", "handler": {"type": "agent", "id": "synthetic-reviewer"},
             "instructions": "keep review policy", "next_status_key": "started_2"},
            {"status_key": "started_2", "handler": {"type": "member", "id": "synthetic-owner"}},
            {"status_key": "done"}, {"status_key": "cancelled"},
        ]}
        if builtin:
            self.workflow["steps"].insert(1, {"status_key": "in_progress", "instructions": "old built-in"})
        self.project = {"id": PROJECT, "archived_at": None}
        self.archived = {"id": ARCHIVED, "archived_at": "2000-01-01T00:00:00Z"}
        self.resources = [{"resource_type": "github_repo", "resource_ref": {
            "url": "https://github.com/example/synthetic-monorepo", "ref": "main", "label": "preserve metadata"}}]
        self.config = {"profile": "synthetic", "workspace_id": "synthetic-workspace", "team_review": {
            "workflow": self.workflow["id"], "reviewer": "synthetic-reviewer", "owner": "synthetic-owner",
            "pass_status": "started_2", "delivery_status": "started_3", "projects": {PROJECT: {
                "repository": "example/synthetic-monorepo", "branch": "main", "developer": "synthetic-developer",
                "recover_missing_handoff": True}}}}
        self.extra_active = []
        self.lose_response = False
        self.verify_backup = None

    def __call__(self, *args):
        self.calls.append(args)
        if args == ("workflow", "get", "synthetic-workflow"):
            return deepcopy(self.workflow)
        if args == ("project", "list"):
            return [deepcopy(self.project), *deepcopy(self.extra_active)]
        if args == ("project", "list", "--archived"):
            return [deepcopy(self.archived)]
        if args[:2] == ("project", "get"):
            return deepcopy(next(p for p in [self.project, self.archived, *self.extra_active] if p["id"] == args[2]))
        if args[:3] == ("project", "workflow", "get"):
            return {"workflow": deepcopy(self.workflow)}
        if args[:3] == ("project", "resource", "list"):
            return deepcopy(self.resources)
        if args[:2] == ("workflow", "update"):
            self.writes.append(args)
            options = dict(zip(args[3::2], args[4::2], strict=True))
            if self.verify_backup:
                self.verify_backup(Path(options["--steps-file"]).parent)
            if self.lose_response:
                raise TimeoutError("synthetic lost response")
            if "--description" in options:
                self.workflow["description"] = options["--description"]
            if "--steps-file" in options:
                self.workflow["steps"] = json.loads(Path(options["--steps-file"]).read_text())
                for step in self.workflow["steps"]:
                    if step.get("handler", {}).get("type") == "none":
                        step["instructions"] = ""
            return deepcopy(self.workflow)
        raise AssertionError(args)

    cli = __call__


class WorkflowContractTests(unittest.TestCase):
    def setUp(self):
        self.cli = FakeCLI()

    def inspect(self):
        return contract.inspect_live(self.cli, self.cli.config, PROJECT, SPEC)

    def test_patch_preserves_controller_gate_and_unrelated_fields(self):
        for builtin in (False, True):
            with self.subTest(builtin=builtin):
                native = FakeCLI(builtin)
                original = deepcopy(native.workflow)
                updated = contract.desired_workflow(original, SPEC)
                self.assertEqual(original, native.workflow)
                self.assertEqual(updated["description"], SPEC["workflow_description"])
                steps = contract.step_map(updated)
                self.assertEqual(steps["unstarted_2"]["next_status_key"], "started_3")
                if builtin:
                    self.assertEqual(steps["in_progress"]["next_status_key"], "started_3")
                    self.assertEqual(steps["in_progress"]["instructions"], steps["unstarted_2"]["instructions"])
                self.assertNotIn("next_status_key", steps["started_3"])
                self.assertEqual(steps["started_3"]["back_status_key"], "unstarted_2")
                self.assertEqual(steps["in_review"]["next_status_key"], "started_2")
                for key in ("in_review", "started_2", "todo", "done", "cancelled"):
                    self.assertEqual(steps[key], contract.step_map(original)[key])
                native.workflow = updated
                # Call the real gate method, without creating a database or network client.
                gate = object.__new__(TeamReview)
                gate.native, gate.policy, gate.delivery_status = native, native.config["team_review"], "started_3"
                project = gate.policy["projects"][PROJECT]
                self.assertTrue(gate.project_binding(PROJECT, project))
                self.assertEqual(contract.binding_errors(updated, native.resources, gate.policy, project), [])

    def test_description_limits_count_characters(self):
        for length in (1, 180):
            with self.subTest(length=length):
                description = "说" * length
                spec = {**SPEC, "workflow_description": description}
                self.assertEqual(contract.desired_workflow(self.cli.workflow, spec)["description"], description)
        for invalid in ("", "说" * 181, None, 180):
            with self.subTest(invalid=invalid):
                spec = {**SPEC, "workflow_description": invalid}
                with self.assertRaisesRegex(contract.ContractError, "workflow_description.*1 to 180"):
                    contract.desired_workflow(self.cli.workflow, spec)

    def test_legacy_spec_preserves_unmanaged_description(self):
        spec = SPEC.copy()
        del spec["workflow_description"]
        self.cli.workflow = contract.desired_workflow(self.cli.workflow, SPEC)
        self.cli.workflow["description"] = "Unmanaged synthetic description"
        report, state = contract.inspect_live(self.cli, self.cli.config, PROJECT, spec)
        self.assertEqual(report["drift"], [])
        self.assertEqual(state["after"]["description"], self.cli.workflow["description"])

    def test_check_drift_is_precise_and_idempotent(self):
        report, state = self.inspect()
        self.assertEqual({(x["status_key"], x["field"]) for x in report["drift"]}, {
            (None, "workflow_description"),
            ("unstarted_2", "instructions"), ("unstarted_2", "next_status_key"),
            ("started_3", "instructions"), ("started_3", "next_status_key")})
        self.assertIn({"status_key": None, "field": "workflow_description",
                       "actual": self.cli.workflow["description"], "expected": SPEC["workflow_description"],
                       "remove": False}, report["drift"])
        self.assertFalse(report["binding_errors"])
        self.assertFalse(self.cli.writes)
        self.assertEqual(report["plan_sha256"], self.inspect()[0]["plan_sha256"])
        self.cli.workflow = state["after"]
        self.assertEqual(self.inspect()[0]["drift"], [])
        contract.step_map(self.cli.workflow)["started_3"]["next_status_key"] = None
        self.assertEqual(len(self.inspect()[0]["drift"]), 1)

    def test_none_handler_development_step_skips_server_stripped_instructions(self):
        for builtin in (False, True):
            with self.subTest(builtin=builtin):
                self.cli = FakeCLI(builtin)
                steps = contract.step_map(self.cli.workflow)
                stripped = ["unstarted_2", "in_progress"] if builtin else ["unstarted_2"]
                for key in stripped:
                    steps[key].update(handler={"type": "none"}, instructions="")
                report, state = self.inspect()
                expected_drift = {(None, "workflow_description"), ("started_3", "instructions"),
                                  ("started_3", "next_status_key")}
                expected_drift.update((key, "next_status_key") for key in stripped)
                self.assertEqual({(x["status_key"], x["field"]) for x in report["drift"]}, expected_drift)
                self.cli.workflow = state["after"]
                report, _ = self.inspect()
                self.assertEqual(report["step_observations"], {
                    "builtin_in_progress_present": builtin,
                    "server_strips_instructions": stripped,
                    "instruction_summary_field": "workflow_description",
                })
                self.assertEqual(report["drift"], [])
                self.assertEqual(report["binding_errors"], [])

    def test_builtin_in_progress_is_observed_even_with_handler(self):
        self.cli = FakeCLI(builtin=True)
        contract.step_map(self.cli.workflow)["in_progress"]["handler"] = {"type": "member", "id": "synthetic-owner"}
        report, _ = self.inspect()
        self.assertEqual(report["step_observations"], {
            "builtin_in_progress_present": True,
            "server_strips_instructions": [],
            "instruction_summary_field": None,
        })

    def test_archived_bindings_are_audited_and_never_rebound(self):
        report, _ = self.inspect()
        self.assertEqual(report["archived_projects"][0]["id"], ARCHIVED)
        self.assertFalse(report["archived_projects"][0]["configured"])
        self.assertEqual(report["archived_projects"][0]["repositories"], [self.cli.resources[0]["resource_ref"]])
        self.cli.config["team_review"]["projects"][ARCHIVED] = {
            **self.cli.config["team_review"]["projects"][PROJECT], "repository": "example/old-repo"}
        report, _ = self.inspect()
        self.assertEqual(report["archived_projects"][0]["binding_errors"], ["repository_or_ref"])
        self.assertFalse(report["binding_errors"])
        self.assertFalse(self.cli.writes)

    @patch.object(contract, "in_checkout", return_value=False)
    def test_binding_drift_and_unconfigured_active_consumers_block_apply(self, _checkout):
        self.cli.resources.append(deepcopy(self.cli.resources[0]))
        self.assertEqual(self.inspect()[0]["binding_errors"][0]["fields"], ["repository_or_ref"])
        self.cli.resources.pop()
        contract.step_map(self.cli.workflow)["in_review"]["handler"]["id"] = "wrong-reviewer"
        self.assertEqual(self.inspect()[0]["binding_errors"][0]["fields"], ["review_handler"])
        contract.step_map(self.cli.workflow)["in_review"]["handler"]["id"] = "synthetic-reviewer"
        self.cli.extra_active = [{"id": "unconfigured-project", "archived_at": None}]
        self.cli.workflow["project_ids"].append("unconfigured-project")
        self.assertIn("unconfigured_project_shares_workflow", self.inspect()[0]["binding_errors"][0]["fields"])
        self.cli.project["archived_at"] = "2000-01-01T00:00:00Z"
        self.assertIn("active_project_is_archived", str(self.inspect()[0]["binding_errors"]))
        with TemporaryDirectory() as temp:
            with self.assertRaisesRegex(contract.ContractError, "binding drift"):
                contract.apply(self.cli, self.cli.config, PROJECT, SPEC, self.inspect()[0]["plan_sha256"], Path(temp).resolve())
        self.assertFalse(self.cli.writes)

    def test_missing_duplicate_steps_and_review_pointer_are_refused(self):
        original = deepcopy(self.cli.workflow)
        self.cli.workflow["steps"] = self.cli.workflow["steps"][2:]
        with self.assertRaisesRegex(contract.ContractError, "missing required"):
            self.inspect()
        self.cli.workflow = deepcopy(original)
        self.cli.workflow["steps"].append(deepcopy(self.cli.workflow["steps"][0]))
        with self.assertRaisesRegex(contract.ContractError, "duplicate"):
            self.inspect()
        self.cli.workflow = original
        contract.step_map(self.cli.workflow)["in_review"]["next_status_key"] = "done"
        with self.assertRaisesRegex(contract.ContractError, "separate binding repair"):
            self.inspect()

    def test_controller_must_explicitly_use_team_delivery_status(self):
        # TeamReview defaults to in_progress, not the team workflow's started_3.
        del self.cli.config["team_review"]["delivery_status"]
        with self.assertRaisesRegex(contract.ContractError, "controller status policy"):
            self.inspect()
        self.assertFalse(self.cli.writes)

    def test_cli_check_exit_codes_and_no_write(self):
        contract.step_map(self.cli.workflow)["unstarted_2"]["handler"] = {"type": "none"}
        with TemporaryDirectory() as temp:
            config = Path(temp) / "controller.json"
            config.write_text(json.dumps(self.cli.config))
            args = ["--check", "--config", str(config), "--project", PROJECT]
            with patch.object(contract, "Multica", return_value=self.cli), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(contract.main(args), 1)
                self.assertTrue(json.loads(output.getvalue())["drift"])
                self.cli.workflow = contract.desired_workflow(self.cli.workflow, SPEC)
                output.seek(0)
                output.truncate()
                self.assertEqual(contract.main(args), 0)
                self.assertEqual(json.loads(output.getvalue())["step_observations"]["server_strips_instructions"],
                                 ["unstarted_2"])
                self.cli.resources.clear()
                self.assertEqual(contract.main(args), 2)
            self.assertFalse(self.cli.writes)
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                contract.main(["--apply", "--config", str(config), "--project", PROJECT])

    def test_incomplete_inventory_fails_instead_of_passing_check(self):
        del self.cli.workflow["project_ids"]
        with self.assertRaisesRegex(contract.ContractError, "inventory unavailable"):
            self.inspect()
        self.cli.workflow["project_ids"] = [ARCHIVED]
        with self.assertRaisesRegex(contract.ContractError, "active project missing"):
            self.inspect()
        self.cli.workflow["project_ids"] = [PROJECT, ARCHIVED]
        def unreadable_archive(*args):
            if args == ("project", "get", ARCHIVED):
                raise contract.ContractError("synthetic archived project inaccessible")
            return self.cli(*args)
        with self.assertRaisesRegex(contract.ContractError, "inaccessible"):
            contract.inspect_live(unreadable_archive, self.cli.config, PROJECT, SPEC)
        self.assertFalse(self.cli.writes)

    @patch.object(contract, "in_checkout", return_value=False)
    def test_explicit_apply_saves_private_rollback_before_one_write(self, _checkout):
        contract.step_map(self.cli.workflow)["unstarted_2"]["handler"] = {"type": "none"}
        report, state = self.inspect()
        original = deepcopy(self.cli.workflow)
        def verify(backup):
            self.assertEqual(json.loads((backup / "snapshot.json").read_text())["before"], original)
            self.assertEqual(json.loads((backup / "rollback-steps.json").read_text()), original["steps"])
            self.assertEqual(json.loads((backup / "rollback-workflow.json").read_text()), {
                "description": original["description"], "steps": original["steps"],
            })
            self.assertEqual(json.loads((backup / "outcome.json").read_text())["state"], "unknown")
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o700)
            for file in backup.iterdir():
                self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        self.cli.verify_backup = verify
        with TemporaryDirectory() as temp:
            backup_root = Path(temp).resolve()
            result = contract.apply(self.cli, self.cli.config, PROJECT, SPEC, report["plan_sha256"], backup_root)
            self.assertTrue(result["applied"])
            self.assertFalse(result["drift"])
            backup = Path(result["backup"])
            self.assertEqual(json.loads((backup / "outcome.json").read_text())["state"], "verified")
            self.assertEqual(self.cli.writes, [(
                "workflow", "update", original["id"], "--description", SPEC["workflow_description"],
                "--steps-file", str(backup / "desired-steps.json"),
            )])
            latest, _ = self.inspect()
            self.assertFalse(contract.apply(self.cli, self.cli.config, PROJECT, SPEC,
                                            latest["plan_sha256"], backup_root)["applied"])
            self.assertEqual(len(self.cli.writes), 1)
            self.assertEqual(state["after"], self.cli.workflow)

    @patch.object(contract, "in_checkout", return_value=False)
    def test_apply_sends_only_the_field_with_drift(self, _checkout):
        for field in ("description", "steps"):
            with self.subTest(field=field), TemporaryDirectory() as temp:
                self.cli = FakeCLI()
                before, desired = self.cli.workflow, contract.desired_workflow(self.cli.workflow, SPEC)
                self.cli.workflow = deepcopy(desired)
                if field == "description":
                    del self.cli.workflow["description"]
                else:
                    self.cli.workflow["steps"] = before["steps"]
                report, _ = self.inspect()
                result = contract.apply(self.cli, self.cli.config, PROJECT, SPEC, report["plan_sha256"], Path(temp).resolve())
                self.assertTrue(result["applied"])
                backup = Path(result["backup"])
                expected_args = {
                    "description": ("--description", desired["description"]),
                    "steps": ("--steps-file", str(backup / "desired-steps.json")),
                }
                self.assertEqual(self.cli.writes, [("workflow", "update", before["id"], *expected_args[field])])
                self.assertEqual(self.cli.workflow, desired)
                if field == "description":
                    self.assertIsNone(json.loads((backup / "rollback-workflow.json").read_text())["description"])

    @patch.object(contract, "in_checkout", return_value=False)
    def test_stale_confirmation_and_changed_state_before_write_are_refused(self, _checkout):
        report, _ = self.inspect()
        with TemporaryDirectory() as temp:
            backup_root = Path(temp).resolve()
            contract.step_map(self.cli.workflow)["todo"]["instructions"] = "concurrent edit"
            with self.assertRaisesRegex(contract.ContractError, "plan changed"):
                contract.apply(self.cli, self.cli.config, PROJECT, SPEC, report["plan_sha256"], backup_root)
            report, _ = self.inspect()
            real_inspect = contract.inspect_live
            count = 0
            def race(*args):
                nonlocal count
                count += 1
                if count == 2:
                    contract.step_map(self.cli.workflow)["todo"]["instructions"] = "second concurrent edit"
                return real_inspect(*args)
            with patch.object(contract, "inspect_live", side_effect=race):
                with self.assertRaisesRegex(contract.ContractError, "no update issued"):
                    contract.apply(self.cli, self.cli.config, PROJECT, SPEC, report["plan_sha256"], backup_root)
            self.assertFalse(self.cli.writes)

    @patch.object(contract, "in_checkout", return_value=False)
    def test_unknown_write_is_not_retried_and_retains_snapshot(self, _checkout):
        self.cli.lose_response = True
        report, _ = self.inspect()
        with TemporaryDirectory() as temp:
            backup_root = Path(temp).resolve()
            with self.assertRaisesRegex(contract.ContractError, "do not replay"):
                contract.apply(self.cli, self.cli.config, PROJECT, SPEC, report["plan_sha256"], backup_root)
            self.assertEqual(len(self.cli.writes), 1)
            outcome = next(backup_root.glob("workflow-*/outcome.json"))
            self.assertEqual(json.loads(outcome.read_text())["state"], "unknown")
            with self.assertRaisesRegex(contract.ContractError, "prior write is unconfirmed"):
                contract.apply(self.cli, self.cli.config, PROJECT, SPEC, report["plan_sha256"], backup_root)
            # A newly checked plan must not hide an older uncertain side effect.
            contract.step_map(self.cli.workflow)["todo"]["instructions"] = "new plan"
            report, _ = self.inspect()
            with self.assertRaisesRegex(contract.ContractError, "prior write is unconfirmed"):
                contract.apply(self.cli, self.cli.config, PROJECT, SPEC, report["plan_sha256"], backup_root)
            self.assertEqual(len(self.cli.writes), 1)

    @patch.object(contract, "in_checkout", return_value=False)
    def test_apply_lock_prevents_concurrent_writes(self, _checkout):
        report, _ = self.inspect()
        with TemporaryDirectory() as temp:
            backup_root = Path(temp).resolve()
            with (backup_root / ".apply.lock").open("a") as lock:
                contract.fcntl.flock(lock, contract.fcntl.LOCK_EX | contract.fcntl.LOCK_NB)
                with self.assertRaisesRegex(contract.ContractError, "backup lock"):
                    contract.apply(self.cli, self.cli.config, PROJECT, SPEC, report["plan_sha256"], backup_root)
            self.assertFalse(self.cli.writes)

    @patch.object(contract, "in_checkout", return_value=False)
    def test_bad_readback_is_unconfirmed_without_rollback_or_retry(self, _checkout):
        for field in ("description", "steps"):
            with self.subTest(field=field), TemporaryDirectory() as temp:
                backup_root = Path(temp).resolve()
                self.cli = FakeCLI()
                report, _ = self.inspect()

                def bad_cli(*args):
                    response = self.cli(*args)
                    if args[:2] == ("workflow", "update"):
                        if field == "description":
                            self.cli.workflow["description"] = "Different description after successful update"
                        else:
                            contract.step_map(self.cli.workflow)["started_2"]["handler"] = {"type": "none"}
                    return response

                with self.assertRaisesRegex(contract.ContractError, "apply unconfirmed"):
                    contract.apply(bad_cli, self.cli.config, PROJECT, SPEC, report["plan_sha256"], backup_root)
                self.assertEqual(len(self.cli.writes), 1)
                outcome = next(backup_root.glob("workflow-*/outcome.json"))
                self.assertEqual(json.loads(outcome.read_text())["state"], "unknown")

    def test_binding_checker_agrees_with_real_gate_on_rejections(self):
        updated = contract.desired_workflow(self.cli.workflow, SPEC)
        for change in ("reviewer", "developer", "owner", "repository", "branch", "workflow"):
            with self.subTest(change=change):
                policy = deepcopy(self.cli.config["team_review"])
                project = policy["projects"][PROJECT]
                if change in project:
                    project[change] = "synthetic-wrong-value"
                else:
                    policy[change] = "synthetic-wrong-value"
                gate = object.__new__(TeamReview)
                self.cli.workflow = deepcopy(updated)
                gate.native, gate.policy, gate.delivery_status = self.cli, policy, "started_3"
                self.assertFalse(gate.project_binding(PROJECT, project))
                self.assertTrue(contract.binding_errors(updated, self.cli.resources, policy, project))

    def test_private_backup_and_unknown_step_fields_guards(self):
        report, _ = self.inspect()
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / ".git").mkdir()
            with self.assertRaisesRegex(contract.ContractError, "Git checkout"):
                contract.apply(self.cli, self.cli.config, PROJECT, SPEC, report["plan_sha256"], root)
            (root / ".git").rmdir()
            root.chmod(0o755)
            with patch.object(contract, "in_checkout", return_value=False), self.assertRaisesRegex(contract.ContractError, "0700"):
                contract.apply(self.cli, self.cli.config, PROJECT, SPEC, report["plan_sha256"], root)
        contract.step_map(self.cli.workflow)["todo"]["future_field"] = True
        with self.assertRaisesRegex(contract.ContractError, "unknown workflow step fields"):
            contract.write_steps(self.cli.workflow)
        self.assertFalse(self.cli.writes)

    def test_native_cli_is_explicit_scoped_and_does_not_leak_stderr(self):
        with patch.dict(os.environ, {"MULTICA_CLI_PATH": "/synthetic/multica"}):
            cli = contract.Multica(self.cli.config)
            with patch.object(contract.subprocess, "run", return_value=SimpleNamespace(
                    returncode=0, stdout='{"ok":true}', stderr="")) as run:
                self.assertEqual(cli("workflow", "get", "synthetic-workflow"), {"ok": True})
                self.assertEqual(run.call_args.args[0], ["/synthetic/multica", "--profile", "synthetic",
                    "--workspace-id", "synthetic-workspace", "workflow", "get", "synthetic-workflow", "--output", "json"])
            with patch.object(contract.subprocess, "run", return_value=SimpleNamespace(
                    returncode=3, stdout="", stderr="private synthetic server context")):
                with self.assertRaises(contract.ContractError) as failure:
                    cli("workflow", "get", "synthetic-workflow")
                self.assertNotIn("private synthetic", str(failure.exception))


if __name__ == "__main__":
    unittest.main()
