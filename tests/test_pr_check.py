"""Execute the distributable workflow's guard against synthetic Git repositories."""
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


TEMPLATE = Path(__file__).resolve().parents[1] / "templates/pr-check.yml"


class BaselineTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Synthetic Test")
        self.git("config", "user.email", "test@example.invalid")
        self.write("README.md", b"Synthetic baseline\n")
        self.commit()
        self.base = self.git("rev-parse", "HEAD").strip()
        source = TEMPLATE.read_text()
        run = source.split("        run: |\n", 1)[1]
        self.script = "\n".join(line[10:] for line in run.splitlines()) + "\n"
        self.output = self.root / "job-output"

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True, stderr=subprocess.PIPE)

    def write(self, name, data):
        target = self.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def commit(self):
        self.git("add", "--all")
        self.git("commit", "-qm", "Synthetic changes")

    def guard(self, **env):
        return subprocess.run(["bash", "-c", self.script], cwd=self.root, capture_output=True, text=True,
                              env={**os.environ, "BASE": self.base, "HEAD": self.git("rev-parse", "HEAD").strip(),
                                   "GITHUB_OUTPUT": str(self.output), **env}, timeout=20)

    def test_clean_diff_handles_unusual_paths_and_emits_path_flags(self):
        self.write("frontend/line\nbreak.txt", b"Synthetic asset\n")
        self.write("backend/local/[literal]*.py", b"# Synthetic module\n")
        self.commit()
        result = self.guard()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_text(), "frontend=true\nbackend_local=true\n")

    def test_distributed_template_does_not_match_its_own_key_detector(self):
        self.write(".github/workflows/pr-check.yml", TEMPLATE.read_bytes())
        self.commit()
        result = self.guard()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_restricted_paths_are_case_insensitive_and_include_renames(self):
        self.git("mv", "README.md", "renamed.txt")
        self.write("nested/RESTRICTED-ASSETS/private.txt", b"Synthetic restricted asset\n")
        self.commit()
        result = self.guard()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("restricted path", result.stderr)
        self.assertFalse(self.output.exists())

    def test_rename_into_restricted_directory_is_blocked(self):
        (self.root / "restricted-assets").mkdir()
        self.git("mv", "README.md", "restricted-assets/renamed.txt")
        self.commit()
        result = self.guard()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("restricted path", result.stderr)

    def test_oversize_blob_and_lfs_pointer_are_blocked(self):
        for name, data in (("asset.bin", b"\0" * (10 * 1024 * 1024 + 1)),
                           ("asset.lfs", b"version https://git-lfs.github.com/spec/v1\n"
                            b"oid sha256:" + b"0" * 64 + b"\nsize 10485761\n")):
            with self.subTest(name=name):
                self.write(name, data)
                self.commit()
                result = self.guard()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("exceeds 10 MiB", result.stderr)
                (self.root / name).unlink()

    def test_private_key_headers_in_modified_files_are_blocked_without_printing_content(self):
        for kind in ("PRIVATE KEY", "RSA PRIVATE KEY", "EC PRIVATE KEY", "DSA PRIVATE KEY",
                     "OPENSSH PRIVATE KEY", "ENCRYPTED PRIVATE KEY", "PGP PRIVATE KEY BLOCK"):
            with self.subTest(kind=kind):
                # No real key material; construct headers to avoid storing key-shaped fixtures.
                self.write("README.md", ("prefix\n-----" + "BEGIN " + kind + "-----\nsynthetic-secret\n").encode())
                self.commit()
                result = self.guard()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("private key header", result.stderr)
                self.assertNotIn("synthetic-secret", result.stderr)

    def test_ssh2_private_key_header_is_blocked(self):
        self.write("synthetic.pem", b"---- BEGIN SSH2 " + b"ENCRYPTED PRIVATE KEY ----\nsynthetic\n")
        self.commit()
        result = self.guard()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("private key header", result.stderr)

    def test_deleted_files_trigger_product_checks_without_content_scan(self):
        self.write("backend/local/delete.py", b"# Synthetic module\n")
        self.commit()
        self.base = self.git("rev-parse", "HEAD").strip()
        (self.root / "backend/local/delete.py").unlink()
        self.commit()
        result = self.guard()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_text(), "frontend=false\nbackend_local=true\n")

    def test_pinned_head_base_and_whitespace_guards_remain_fail_closed(self):
        self.write("clean.txt", b"Synthetic change\n")
        self.commit()
        self.assertNotEqual(self.guard(HEAD=self.base).returncode, 0)
        self.assertNotEqual(self.guard(BASE="f" * 40).returncode, 0)
        self.write("whitespace.txt", b"trailing space \n")
        self.commit()
        self.assertNotEqual(self.guard().returncode, 0)

    def test_moving_out_of_product_directory_still_triggers_its_checks(self):
        self.write("frontend/move.txt", b"Synthetic moved file\n")
        self.commit()
        self.base = self.git("rev-parse", "HEAD").strip()
        self.git("mv", "frontend/move.txt", "moved.txt")
        self.commit()
        result = self.guard()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output.read_text(), "frontend=true\nbackend_local=false\n")


if __name__ == "__main__":
    unittest.main()
