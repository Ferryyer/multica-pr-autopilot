import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "prepare_handoff_bundle.py"


class MemberHandoffTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "member repo"
        self.repo.mkdir()
        self.bundle = self.root / "handoff bundle.bundle"
        self.comment = self.root / "handoff comment.md"
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        HOME=str(self.root / "synthetic-member"), LOGNAME="synthetic-member")
        self.git("init", "--initial-branch=main")
        self.base = self.commit_file("README.md", "base")
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("switch", "-c", "work/repair")

    def git(self, *args, cwd=None, check=True):
        return subprocess.run(
            ["git", "-c", "user.name=Synthetic Author", "-c", "user.email=author@example.invalid", *args],
            cwd=cwd or self.repo, env=self.env, capture_output=True, text=True, check=check,
        )

    def rev(self, ref="HEAD", cwd=None):
        return self.git("rev-parse", ref, cwd=cwd).stdout.strip()

    def commit_file(self, name, content, message="change"):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        self.git("add", "--", name)
        self.git("commit", "-m", message)
        return self.rev()

    def prepare(self, *args, summary="单测通过，浏览器已核验"):
        return subprocess.run(
            [sys.executable, str(TOOL), "--repo", str(self.repo), "--issue", "TASK-123",
             "--output-bundle", str(self.bundle), "--output-comment", str(self.comment),
             "--test-summary", summary, *args], cwd=self.root, env=self.env,
            capture_output=True, text=True,
        )

    def assert_refused(self, result, message):
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn(message, result.stderr)
        self.assertFalse(self.bundle.exists())
        self.assertFalse(self.comment.exists())

    def test_incremental_handoff_restores_exact_head_and_prerequisite(self):
        self.commit_file("src/change.txt", "first")
        head = self.commit_file(".env.example", "DEMO_VALUE=placeholder")
        index = self.repo / ".git" / "index"
        index_mtime = index.stat().st_mtime_ns

        result = self.prepare()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(index.stat().st_mtime_ns, index_mtime)
        self.assertEqual(self.git("status", "--porcelain").stdout, "")
        self.assertEqual(self.rev(), head)
        for path in (self.bundle, self.comment):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        digest = hashlib.sha256(self.bundle.read_bytes()).hexdigest()
        expected = dict(issue="TASK-123", target_branch="main", base=self.base, head_ref="work/repair",
                        head=head, bundle_filename=self.bundle.name, bundle_sha256=digest, commit_count=2,
                        test_summary="单测通过，浏览器已核验")
        comment = self.comment.read_text(encoding="utf-8")
        self.assertIn(head, comment)
        self.assertNotIn(str(self.root), comment)
        self.assertNotIn("synthetic-member", comment)
        self.assertEqual(json.loads(comment.split("```bundle-handoff\n")[1].split("\n```")[0]),
                         expected)
        output = json.loads(result.stdout)
        upload = output.pop("upload_command")
        self.assertEqual(output, expected)
        self.assertIn('"$MULTICA_CLI_PATH" issue comment add TASK-123', upload)
        self.assertIn("--attachment './handoff bundle.bundle'", upload)
        self.assertTrue(upload.endswith(' && "$MULTICA_CLI_PATH" issue status TASK-123 started_3'))

        receiver = self.root / "receiver"
        receiver.mkdir()
        self.git("init", "--initial-branch=main", cwd=receiver)
        absent = self.git("bundle", "verify", self.bundle, cwd=receiver, check=False)
        self.assertNotEqual(absent.returncode, 0)
        self.assertIn(self.base, absent.stderr)
        self.git("fetch", "--no-tags", self.repo, "refs/heads/main:refs/remotes/origin/main", cwd=receiver)
        self.git("bundle", "verify", self.bundle, cwd=receiver)
        exported = self.git("bundle", "list-heads", self.bundle, cwd=receiver).stdout
        self.assertEqual(exported, f"{head} refs/heads/work/repair\n")
        self.git("fetch", "--no-tags", self.bundle, "refs/heads/work/repair:refs/heads/received", cwd=receiver)
        self.assertEqual(self.rev("received", cwd=receiver), head)

    def test_explicit_target_base_and_non_current_head(self):
        head = self.commit_file("feature.txt", "implementation")
        self.git("update-ref", "refs/remotes/origin/release/v1", self.base)
        self.git("switch", "main")
        for base_option in ("--target-branch", "--base-ref"):
            with self.subTest(base_option=base_option):
                value = "release/v1" if base_option == "--target-branch" else "origin/release/v1"
                result = self.prepare(base_option, value, "--head-ref", "work/repair")
                self.assertEqual(result.returncode, 0, result.stderr)
                output = json.loads(result.stdout)
                self.assertEqual((output["target_branch"], output["base"], output["head"]),
                                 ("release/v1", self.base, head))
                self.bundle.unlink()
                self.comment.unlink()

    def test_detached_head_is_refused(self):
        self.commit_file("feature.txt", "implementation")
        self.git("switch", "--detach")
        self.assert_refused(self.prepare(), "detached HEAD")

    def test_staged_unstaged_and_untracked_sensitive_files_are_refused(self):
        self.commit_file("feature.txt", "implementation")
        path = self.repo / "feature.txt"
        path.write_text("dirty", encoding="utf-8")
        self.assert_refused(self.prepare(), "working tree is dirty")
        self.git("add", "feature.txt")
        self.assert_refused(self.prepare(), "working tree is dirty")
        self.git("restore", "--staged", "--worktree", "feature.txt")
        sensitive = self.repo / ".env"
        sensitive.write_text("private-fixture-value", encoding="utf-8")
        result = self.prepare()
        self.assert_refused(result, '".env" [environment-file]')
        self.assertNotIn("private-fixture-value", result.stderr)

    def test_identical_base_and_head_are_refused(self):
        self.assert_refused(self.prepare(), "no new commits")

    def test_non_ancestor_base_is_refused(self):
        self.commit_file("feature.txt", "implementation")
        self.git("switch", "main")
        head = self.commit_file("target.txt", "advanced independently")
        self.git("update-ref", "refs/remotes/origin/main", head)
        self.git("switch", "work/repair")
        self.assert_refused(self.prepare(), "base is not an ancestor of head")

    def test_deleted_env_is_identified_by_historical_commit(self):
        introduced = self.commit_file("config/.env", "private-fixture-value")
        self.git("rm", "config/.env")
        self.git("commit", "-m", "remove local config")
        result = self.prepare()
        self.assert_refused(result, f'{introduced} "config/.env" [environment-file]')
        self.assertNotIn("private-fixture-value", result.stderr)

    def test_deleted_credential_across_chunk_boundary_is_not_echoed(self):
        token = b"ghp" + b"_" + b"F" * 36
        introduced = self.commit_file("src/example.bin", b"\x00" * (128 * 1024 - 2) + token)
        self.git("rm", "src/example.bin")
        self.git("commit", "-m", "remove transient test file")
        result = self.prepare()
        self.assert_refused(result, f'{introduced} "src/example.bin" [github-token]')
        self.assertNotIn(token.decode(), result.stderr)

    def test_credential_in_prerequisite_subject_is_not_published(self):
        token = "AK" + "IA" + "T" * 16
        self.git("switch", "main")
        base = self.commit_file("baseline.txt", "content", message=token)
        self.git("update-ref", "refs/remotes/origin/main", base)
        self.git("switch", "work/repair")
        self.git("reset", "--hard", base)
        self.commit_file("feature.txt", "implementation")
        result = self.prepare()
        self.assert_refused(result, f"{base} <bundle prerequisite subject> [aws-access-key]")
        self.assertNotIn(token, result.stderr)

    def test_private_test_summary_is_not_published_or_echoed(self):
        self.commit_file("feature.txt", "implementation")
        for private in (str(self.repo), r"C:\Users\private\repo", "synthetic-member"):
            with self.subTest(private=private):
                result = self.prepare(summary=f"tests passed ({private})")
                self.assert_refused(result, "test_summary must exclude local paths and HOME usernames")
                self.assertNotIn(private, result.stderr)

    def test_existing_output_is_preserved(self):
        self.commit_file("feature.txt", "implementation")
        self.comment.write_text("prior handoff", encoding="utf-8")
        result = self.prepare()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("output files must not already exist", result.stderr)
        self.assertEqual(self.comment.read_text(encoding="utf-8"), "prior handoff")
        self.assertFalse(self.bundle.exists())

    def test_skill_frontmatter_and_unicode_budget(self):
        content = (ROOT / "instructions" / "member-handoff.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(content), 4500)
        first, name, description, last, *_ = content.splitlines()
        self.assertEqual((first, name, last), ("---", "name: member-handoff", "---"))
        self.assertRegex(description, r"^description: \S[^:\n]+$")


if __name__ == "__main__":
    unittest.main()
