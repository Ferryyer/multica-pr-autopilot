"""Exercise dispatch/reconcile, including invalid receipts accepted by legacy code."""
import copy
import hashlib
import json
from pathlib import Path
import unittest

import test_team_review as lane
from team_review import TeamReview, review_result

VERSION = "review-evidence/v1"
TARGETS = [{"kind": "platform", "name": "macOS"}, {"kind": "account", "name": "Feishu owner"}]


class EvidenceTests(unittest.TestCase):
    setUp = lane.Tests.setUp
    github = lane.Tests.github
    delivery = lane.Tests.delivery

    def dispatch(self, *, title="Fix Feishu UI",
                 description="Restore the UI and refresh every three hours. !file[System Volume Information](attachment)"):
        self.issue.update(title=title, description=description)
        self.native.comments = [{"id": "later", "issue_id": self.issue["id"], "author_type": "member",
                                 "content": "Also fix resource reuse."},
                                {"id": "run", "issue_id": self.issue["id"], "author_type": "member",
                                 "content": f"Native macOS UI and three-hour refresh verified with owner Feishu account on {self.head}; results recorded."}]
        self.gate.policy["projects"]["project"]["evidence_protocol"] = {"version": VERSION, "targets": copy.deepcopy(TARGETS)}
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        self.claim = json.loads(self.native.runs[0]["handoff_note"])
        self.value = {k: self.claim[k] for k in ("claim", "base", "head")}
        self.value.update(outcome="pass", summary="Static diff inspected; independent acceptance still required.", findings=[], resolved=[])
        requirements = []
        for field in ("title", "description"):
            quote = self.issue[field]
            requirements.append({"id": field, "origin": {"source": field, "start": 0, "end": len(quote), "quote": quote},
                                 "status": "covered", "reason": "UI and refresh code traced", "references": [
                                     {"kind": "code", "head": self.head, "path": "client.py", "line": 1}]})
        observation = {"kind": "observation", "head": self.head, "source": "comment:run", "start": 0,
                       "end": len(self.native.comments[1]["content"]), "quote": self.native.comments[1]["content"]}
        self.value["evidence"] = {
            "version": VERSION, "context_sha256": self.claim["context_sha256"], "requirements": requirements,
            "static": {"status": "complete", "reason": "entire merge diff inspected"},
            "tests": {"status": "verified", "head": self.head, "check_ids": [1], "reason": "trusted exact-head CI"},
            "targets": [{**t, "status": "verified", "reason": "cited owner observation", "references": [copy.deepcopy(observation)]}
                        for t in TARGETS], "skills": [], "readiness": "ready",
        }

    def submit(self):
        self.native.runs[0].update(status="completed", result={"output": "```pr-review\n" + json.dumps(self.value) + "\n```"})
        self.gate.tick()
        with self.relay.db() as db:
            self.result = json.loads(db.execute("SELECT result FROM team_review ORDER BY rowid DESC LIMIT 1").fetchone()[0])

    def rejected(self):
        self.submit()
        self.assertEqual(self.issue["status"], "blocked")
        self.assertEqual(self.result["outcome"], "awaiting_verification")
        self.assertNotIn("human_acceptance", [p["status"] for p in self.native.updates])

    def test_new_claim_requires_receipt_before_advancing(self):
        self.dispatch()
        del self.value["evidence"]
        self.rejected()

    def test_full_declared_evidence_reaches_human_acceptance_only(self):
        self.dispatch()
        self.submit()
        self.assertEqual(self.issue["status"], "human_acceptance")
        self.assertEqual(self.result["evidence"]["readiness"], "ready")
        self.assertNotIn("done", [p["status"] for p in self.native.updates])

    def test_later_unrelated_fix_cannot_replace_original_source(self):
        self.dispatch()
        text = self.native.comments[0]["content"]
        self.value["evidence"]["requirements"][0]["origin"] = {
            "source": "comment:later", "start": 0, "end": len(text), "quote": text}
        self.rejected()

    def test_cannot_omit_description_by_only_covering_title(self):
        self.dispatch()
        self.value["evidence"]["requirements"].pop()
        self.rejected()

    def test_equivalent_sources_can_share_behavior_and_covered_evidence(self):
        self.dispatch(title="Fix the login crash", description="Fix the login crash")
        primary, alias = self.value["evidence"]["requirements"]
        primary["reason"] = "Login crash path traced in client.py"
        alias.update(reason="Same behavior as title; source alias only",
                     status=primary["status"], references=copy.deepcopy(primary["references"]))
        expected = copy.deepcopy(self.value["evidence"]["requirements"])
        self.submit()
        self.assertEqual(self.issue["status"], "human_acceptance")
        self.assertEqual(self.result["evidence"]["requirements"], expected)
        self.assertNotIn("done", [p["status"] for p in self.native.updates])

    def test_equivalent_sources_preserve_shared_verification_gap(self):
        self.dispatch(title="修复登录崩溃", description="登录时不应崩溃")
        primary, alias = self.value["evidence"]["requirements"]
        primary.update(status="unverified", reason="Login behavior lacks exact-head evidence", references=[])
        alias.update(reason="Same behavior as title; source alias only",
                     status=primary["status"], references=copy.deepcopy(primary["references"]))
        self.value["evidence"]["readiness"] = "gaps"
        self.submit()
        self.assertEqual(self.issue["status"], "human_acceptance")
        self.assertEqual(self.result["outcome"], "pass")
        self.assertEqual(self.result["evidence"]["readiness"], "gaps")
        self.assertEqual([r["status"] for r in self.result["evidence"]["requirements"]],
                         ["unverified", "unverified"])

    def test_equivalent_sources_still_require_both_origins(self):
        self.dispatch(title="Fix the login crash", description="Fix the login crash")
        self.value["evidence"]["requirements"].pop()
        self.rejected()
        self.assertIn("original source field omitted", self.result["summary"])

    def test_equivalent_context_reference_cannot_replace_second_origin(self):
        self.dispatch(title="Fix the login crash", description="Fix the login crash")
        alias = self.value["evidence"]["requirements"].pop()
        self.value["evidence"]["requirements"][0]["references"].append(
            {"kind": "context", "head": self.head, **alias["origin"]})
        self.rejected()
        self.assertIn("original source field omitted", self.result["summary"])

    def test_partial_implementation_cannot_claim_readiness(self):
        self.dispatch()
        self.value["evidence"]["requirements"][1].update(status="partial", reason="UI fixed; three-hour refresh missing")
        self.rejected()

    def test_partial_requirements_can_report_static_pass_with_gaps(self):
        self.dispatch()
        e = self.value["evidence"]
        e["requirements"][1].update(status="unverified", reason="Existing records do not establish original acceptance")
        e["readiness"] = "gaps"
        self.submit()
        self.assertEqual(self.issue["status"], "human_acceptance")
        self.assertEqual(self.result["outcome"], "pass")
        self.assertEqual(self.result["findings"], [])

    def test_attachment_display_name_cannot_be_observation(self):
        self.dispatch()
        ref = self.value["evidence"]["targets"][0]["references"][0]
        ref.update(kind="attachment", name="System Volume Information", quote="Error dialog")
        self.rejected()

    def test_invented_screenshot_text_cannot_be_an_original_quote(self):
        self.dispatch()
        self.value["evidence"]["requirements"][0]["origin"]["quote"] = "System Volume Information error dialog"
        self.rejected()

    def test_static_pass_cannot_mark_unverified_platform_ready(self):
        self.dispatch()
        self.value["evidence"]["targets"][0].update(status="unverified", references=[], reason="macOS not exercised")
        self.rejected()

    def test_static_pass_with_platform_and_account_gaps_preserves_them(self):
        self.dispatch()
        e = self.value["evidence"]
        e.update(readiness="gaps")
        for target in e["targets"]:
            target.update(status="unverified", references=[], reason="No native/real-account run available")
        self.submit()
        self.assertEqual(self.issue["status"], "human_acceptance")
        self.assertEqual([t["status"] for t in self.result["evidence"]["targets"]], ["unverified", "unverified"])
        self.assertEqual(self.result["findings"], [])

    def test_verified_target_requires_frozen_head_observation(self):
        self.dispatch()
        self.value["evidence"]["targets"][0]["references"] = []
        self.rejected()

    def test_stale_test_head_cannot_prove_current_tests(self):
        self.dispatch()
        self.value["evidence"]["tests"]["head"] = lane.NEXT
        self.rejected()

    def test_unknown_ci_id_cannot_prove_tests(self):
        self.dispatch()
        self.value["evidence"]["tests"]["check_ids"] = [999]
        self.rejected()

    def test_target_scope_cannot_omit_account(self):
        self.dispatch()
        self.value["evidence"]["targets"].pop()
        self.rejected()

    def test_code_reference_cannot_point_to_stale_head(self):
        self.dispatch()
        self.value["evidence"]["requirements"][0]["references"][0]["head"] = lane.NEXT
        self.rejected()

    def test_untrusted_ci_can_pass_static_but_cannot_prove_tests(self):
        self.gate.policy["projects"]["project"]["review_all_bases"] = True
        self.checks = None
        self.dispatch()
        self.rejected()

    def test_untrusted_ci_with_honest_gap_preserves_static_pass(self):
        self.gate.policy["projects"]["project"]["review_all_bases"] = True
        self.checks = None
        self.dispatch()
        self.value["evidence"].update(readiness="gaps")
        self.value["evidence"]["tests"].update(status="unverified", check_ids=[], reason="No trusted CI for this head")
        self.submit()
        self.assertEqual(self.issue["status"], "human_acceptance")
        self.assertEqual(self.result["evidence"]["tests"]["status"], "unverified")

    def test_unknown_skill_cannot_be_recorded_as_loaded(self):
        self.dispatch()
        self.value["evidence"]["skills"] = [{"name": "unread-imaginary-skill", "sha256": "f" * 64, "reason": "needed"}]
        self.rejected()

    def test_actual_module_hash_and_reason_can_be_recorded(self):
        self.dispatch()
        p = Path(__file__).resolve().parents[1] / "instructions/review-evidence/skills/test-analysis.md"
        self.value["evidence"]["skills"] = [{"name": "test-analysis", "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                                               "reason": "Inspecting exact-head test evidence"}]
        self.submit()
        self.assertEqual(self.issue["status"], "human_acceptance")

    def test_incomplete_static_review_cannot_pass(self):
        self.dispatch()
        self.value["evidence"]["static"]["status"] = "incomplete"
        self.rejected()

    def test_changed_context_bytes_fail_before_status_advance(self):
        self.dispatch()
        path = Path(self.claim["context_file"])
        path.write_text(path.read_text() + " ")
        self.rejected()

    def test_missing_context_fails_to_verification_without_crashing(self):
        self.dispatch()
        Path(self.claim["context_file"]).unlink()
        self.rejected()

    def test_inflight_legacy_claim_ignores_new_configuration(self):
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        claim = json.loads(self.native.runs[0]["handoff_note"])
        self.assertNotIn("evidence_contract", claim)
        self.gate.policy["projects"]["project"]["evidence_protocol"] = {"version": "future"}
        # Restart the controller; do not reinterpret persisted claims.
        self.gate = TeamReview(self.relay, self.github, lambda *_: "/trusted/snapshot.git")
        self.value = {k: claim[k] for k in ("claim", "base", "head")}
        self.value.update(outcome="pass", summary="legacy pass", findings=[], resolved=[])
        self.submit()
        self.assertEqual(self.issue["status"], "human_acceptance")

    def test_preparing_opt_in_claim_freezes_version_and_targets_across_retry(self):
        self.gate.policy["projects"]["project"]["evidence_protocol"] = {"version": VERSION, "targets": copy.deepcopy(TARGETS)}
        def unavailable(*args):
            raise OSError("mirror temporarily unavailable")
        self.gate.materializer = unavailable
        with self.assertRaises(OSError):
            self.gate.consider(self.issue, self.delivery())
        with self.relay.db() as db:
            first = json.loads(db.execute("SELECT claim FROM team_review").fetchone()[0])
        self.gate.policy["projects"]["project"]["evidence_protocol"] = {"version": "future"}
        self.gate.materializer = lambda *_: "/trusted/snapshot.git"
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        second = json.loads(self.native.runs[0]["handoff_note"])
        self.assertEqual(second["evidence_contract"], first["evidence_contract"])
        self.assertEqual(second["evidence_contract"]["version"], VERSION)

    def test_preparing_legacy_claim_stays_legacy_after_opt_in(self):
        def unavailable(*args):
            raise OSError("mirror temporarily unavailable")
        self.gate.materializer = unavailable
        with self.assertRaises(OSError):
            self.gate.consider(self.issue, self.delivery())
        self.gate.policy["projects"]["project"]["evidence_protocol"] = {"version": VERSION, "targets": copy.deepcopy(TARGETS)}
        self.gate.materializer = lambda *_: "/trusted/snapshot.git"
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        self.assertNotIn("evidence_contract", json.loads(self.native.runs[0]["handoff_note"]))

    def test_unknown_new_protocol_is_rejected_before_claim_or_dispatch(self):
        self.gate.policy["projects"]["project"]["evidence_protocol"] = {"version": "future"}
        with self.assertRaises(ValueError):
            self.gate.consider(self.issue, self.delivery())
        self.assertEqual(self.native.updates, [])
        with self.relay.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM team_review").fetchone()[0], 0)

    def test_new_issue_revision_cannot_redefine_preparing_contract(self):
        self.gate.policy["projects"]["project"]["evidence_protocol"] = {"version": VERSION, "targets": copy.deepcopy(TARGETS)}
        def unavailable(*args):
            raise OSError("temporary")
        self.gate.materializer = unavailable
        with self.assertRaises(OSError):
            self.gate.consider(self.issue, self.delivery())
        self.issue.update(revision=2, description="Unrelated new request")
        self.gate.materializer = lambda *_: "/trusted/snapshot.git"
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "stale")
        self.assertEqual(self.native.updates, [])

    def test_old_finding_cannot_disappear_in_new_protocol(self):
        self.dispatch()
        finding = {"id": "old", "path": "client.py", "line": 1, "severity": "P1", "trigger": "retry",
                   "actual": "lost", "expected": "retained", "evidence": "client.py:1", "blocking": True, "locally_fixable": True}
        self.value.update(outcome="rework", findings=[finding])
        self.value["evidence"]["readiness"] = "gaps"
        self.submit()
        self.assertEqual(self.issue["status"], lane.READY)
        self.head = lane.NEXT
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        self.claim = json.loads(self.native.runs[0]["handoff_note"])
        self.assertEqual(self.claim["previous"], [finding])
        # Use an otherwise well-formed fresh report; the legacy blocker gate runs first.
        self.value.update({k: self.claim[k] for k in ("claim", "base", "head")})
        self.value.update(outcome="pass", findings=[], resolved=[])
        self.rejected()
        self.assertIn("blocking finding", self.result["summary"])

    def test_old_finding_positive_resolution_preserved_on_new_head(self):
        self.dispatch()
        finding = {"id": "old", "path": "client.py", "line": 1, "severity": "P1", "trigger": "retry",
                   "actual": "lost", "expected": "retained", "evidence": "client.py:1", "blocking": True, "locally_fixable": True}
        self.value.update(outcome="rework", findings=[finding])
        self.value["evidence"]["readiness"] = "gaps"
        self.submit()
        self.assertEqual(self.issue["status"], lane.READY)
        self.head = lane.NEXT
        self.dispatch()
        self.value["resolved"] = [{"id": "old", "evidence": "client.py:1 retry now retains result on exact new head"}]
        self.submit()
        self.assertEqual(self.issue["status"], "human_acceptance")
        self.assertEqual(self.result["resolved"][0]["id"], "old")

    def test_v1_valid_evidence_cannot_override_current_pr_head(self):
        self.dispatch()
        self.head = lane.NEXT
        self.native.runs[0].update(status="completed", result={"output": "```pr-review\n" + json.dumps(self.value) + "\n```"})
        self.gate.tick()
        self.assertEqual(self.issue["status"], lane.READY)
        self.assertNotIn("human_acceptance", [p["status"] for p in self.native.updates])

    def test_structural_validator_does_not_claim_semantic_coverage(self):
        self.dispatch()
        # A plausible but irrelevant code citation passes structural validation.
        # This is an explicit evaluation boundary, not a semantic success label.
        for r in self.value["evidence"]["requirements"]:
            r["references"][0]["path"] = "resource_reuse.py"
        self.assertEqual(review_result(self.value, self.claim)["outcome"], "pass")

    def _scoped_targets(self):
        return [
            {"kind": "platform", "name": "macOS", "paths": ["apps/desktop/", "ops/macos.py"]},
            {"kind": "account", "name": "Feishu owner", "paths": ["feishu/"]},
        ]

    def _install_pr_files(self, pages, *, changed_files="auto"):
        original_github = self.github
        routes = []

        def github(route, paginate=False):
            routes.append((route, paginate))
            if "/pulls/5/files?" in route:
                self.assertTrue(paginate)
                return pages
            result = original_github(route, paginate)
            if "/pulls/" in route:
                if changed_files == "auto":
                    result["changed_files"] = len({f["filename"] for page in pages for f in page})
                elif changed_files is not None:
                    result["changed_files"] = changed_files
            return result

        self.gate.gh = github
        return routes

    def _assert_no_transient_leak(self):
        self.assertNotIn("changed_paths", self.claim)
        for target in self.claim["evidence_contract"]["targets"]:
            self.assertEqual(set(target), {"kind", "name"})
        with self.relay.db() as db:
            stored = json.loads(db.execute(
                "SELECT claim FROM team_review ORDER BY rowid DESC LIMIT 1").fetchone()[0])
            claimed = [json.loads(r[0]) for r in db.execute(
                "SELECT data FROM facts WHERE kind='team_review.claimed'").fetchall()]
        self.assertNotIn("changed_paths", stored)
        for fact in claimed:
            self.assertNotIn("changed_paths", fact)

    def test_targets_without_paths_make_no_pr_files_request(self):
        routes = self._install_pr_files([[{"filename": "docs/only.md"}]])
        self.dispatch()
        self.assertFalse(any("/files?" in r for r, _ in routes))
        self.assertEqual(self.claim["evidence_contract"]["targets"],
                         [{"kind": "account", "name": "Feishu owner"},
                          {"kind": "platform", "name": "macOS"}])
        self._assert_no_transient_leak()

    def test_scoped_targets_zero_matching_paths_freeze_empty_and_reach_ready(self):
        routes = self._install_pr_files([[
            {"filename": "docs/guide.md"},
            {"filename": "feishu_helper.py"},
            {"filename": "ops/macos.py.bak"},
        ]])
        self.gate.policy["projects"]["project"]["evidence_protocol"] = {
            "version": VERSION, "targets": self._scoped_targets(),
        }
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        self.assertTrue(any("/pulls/5/files?per_page=100" in r and p for r, p in routes))
        self.claim = json.loads(self.native.runs[0]["handoff_note"])
        self.assertEqual(self.claim["evidence_contract"]["targets"], [])
        self._assert_no_transient_leak()
        self.value = {k: self.claim[k] for k in ("claim", "base", "head")}
        self.value.update(outcome="pass", summary="Scoped targets unmatched.", findings=[], resolved=[])
        requirements = [
            {"id": f, "origin": {"source": f, "start": 0, "end": len(self.issue[f]), "quote": self.issue[f]},
             "status": "covered", "reason": "Docs/helper inspected",
             "references": [{"kind": "code", "head": self.head, "path": "feishu_helper.py", "line": 1}]}
            for f in ("title", "description")
        ]
        self.value["evidence"] = {
            "version": VERSION, "context_sha256": self.claim["context_sha256"],
            "requirements": requirements,
            "static": {"status": "complete", "reason": "complete diff inspected"},
            "tests": {"status": "verified", "head": self.head, "check_ids": [1], "reason": "exact-head CI"},
            "targets": [], "skills": [], "readiness": "ready",
        }
        self.submit()
        self.assertEqual(self.issue["status"], "human_acceptance")
        self.assertEqual(self.result["evidence"]["readiness"], "ready")
        self.assertEqual(self.result["evidence"]["targets"], [])

    def test_scoped_targets_partial_match_freezes_only_matched_target(self):
        for path, expected in (
            ("feishu/cards.py", [{"kind": "account", "name": "Feishu owner"}]),
            ("ops/macos.py", [{"kind": "platform", "name": "macOS"}]),
        ):
            with self.subTest(path=path):
                self.setUp()
                self._install_pr_files([[{"filename": path}]])
                self.native.comments = [{"id": "obs", "issue_id": self.issue["id"], "author_type": "member",
                                         "content": f"Verified scoped target on {self.head}"}]
                self.gate.policy["projects"]["project"]["evidence_protocol"] = {
                    "version": VERSION, "targets": self._scoped_targets(),
                }
                self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
                self.claim = json.loads(self.native.runs[0]["handoff_note"])
                self.assertEqual(self.claim["evidence_contract"]["targets"], expected)
                self._assert_no_transient_leak()
                obs_text = self.native.comments[0]["content"]
                self.value = {k: self.claim[k] for k in ("claim", "base", "head")}
                self.value.update(outcome="pass", summary="Matched target verified.", findings=[], resolved=[])
                self.value["evidence"] = {
                    "version": VERSION, "context_sha256": self.claim["context_sha256"],
                    "requirements": [
                        {"id": f, "origin": {"source": f, "start": 0, "end": len(self.issue[f]), "quote": self.issue[f]},
                         "status": "covered", "reason": "covered",
                         "references": [{"kind": "code", "head": self.head, "path": path, "line": 1}]}
                        for f in ("title", "description")
                    ],
                    "static": {"status": "complete", "reason": "complete"},
                    "tests": {"status": "verified", "head": self.head, "check_ids": [1], "reason": "CI"},
                    "targets": [{**expected[0], "status": "verified", "reason": "observed",
                                 "references": [{"kind": "observation", "head": self.head, "source": "comment:obs",
                                                 "start": 0, "end": len(obs_text), "quote": obs_text}]}],
                    "skills": [], "readiness": "ready",
                }
                self.submit()
                self.assertEqual(self.issue["status"], "human_acceptance")

    def test_scoped_targets_match_previous_filename_and_do_not_leak_across_retry(self):
        self._install_pr_files([[{
            "filename": "archive/legacy_card.py",
            "previous_filename": "feishu/legacy_card.py",
            "status": "renamed",
        }]], changed_files=1)
        self.gate.policy["projects"]["project"]["evidence_protocol"] = {
            "version": VERSION, "targets": self._scoped_targets(),
        }
        def unavailable(*_):
            raise OSError("temporary mirror failure")
        self.gate.materializer = unavailable
        with self.assertRaises(OSError):
            self.gate.consider(self.issue, self.delivery())
        self.gate.materializer = lambda *_: "/trusted/snapshot.git"
        self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
        self.claim = json.loads(self.native.runs[0]["handoff_note"])
        self.assertEqual(self.claim["evidence_contract"]["targets"],
                         [{"kind": "account", "name": "Feishu owner"}])
        self._assert_no_transient_leak()

    def test_scoped_targets_fail_closed_when_changed_files_mismatches_or_missing(self):
        for changed_files in (3, None, True):
            with self.subTest(changed_files=changed_files):
                self.setUp()
                self._install_pr_files([[{"filename": "docs/a.md"}, {"filename": "docs/b.md"}]],
                                       changed_files=changed_files)
                self.gate.policy["projects"]["project"]["evidence_protocol"] = {
                    "version": VERSION, "targets": self._scoped_targets(),
                }
                self.assertEqual(self.gate.consider(self.issue, self.delivery()), "handed_off")
                self.claim = json.loads(self.native.runs[0]["handoff_note"])
                self.assertEqual(self.claim["evidence_contract"]["targets"],
                                 [{"kind": "account", "name": "Feishu owner"},
                                  {"kind": "platform", "name": "macOS"}])
                self._assert_no_transient_leak()

    def test_invalid_target_paths_are_rejected_before_claim(self):
        for bad_paths in (None, [], "feishu/", [""], ["   "], ["/abs/file.py"],
                          ["../escape.py"], ["feishu/../escape.py"], [123]):
            with self.subTest(bad_paths=bad_paths):
                self.setUp()
                self._install_pr_files([[{"filename": "docs/a.md"}]])
                targets = self._scoped_targets()
                targets[0]["paths"] = bad_paths
                self.gate.policy["projects"]["project"]["evidence_protocol"] = {
                    "version": VERSION, "targets": targets,
                }
                with self.assertRaisesRegex(ValueError, "invalid target paths"):
                    self.gate.consider(self.issue, self.delivery())
                self.assertEqual(self.native.updates, [])
                with self.relay.db() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM team_review").fetchone()[0], 0)
