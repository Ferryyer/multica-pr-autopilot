from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from pr_conflicts import preview, review_context


class EarlierPRTests(unittest.TestCase):
    def test_each_pr_can_land_alone_but_one_order_conflicts(self):
        with TemporaryDirectory() as directory:
            def git(*args, check=True):
                return subprocess.run(["git", "-C", directory, "-c", "user.name=Tests",
                                       "-c", "user.email=tests@example.invalid", *args],
                                      capture_output=True, check=check)
            git("init", "--quiet", "-b", "main")
            root = Path(directory)
            payload = root / "shared.txt"
            payload.write_text("base\n")
            git("add", "shared.txt")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD").stdout.decode().strip()
            heads = {}
            for branch, value in (("older", "first"), ("newer", "second"), ("clean", "base")):
                git("checkout", "--quiet", "-b", branch, base)
                payload.write_text(value + "\n")
                if branch == "clean":
                    (root / "other.txt").write_text("independent\n")
                    git("add", "other.txt")
                git("add", "shared.txt")
                git("commit", "-qm", branch)
                heads[branch] = git("rev-parse", "HEAD").stdout.decode().strip()
            git("update-ref", "refs/preview/pr/1", heads["older"])
            git("update-ref", "refs/preview/pr/2", heads["clean"])
            result = preview(git, base, heads["newer"], [
                {"pr": 1, "head": heads["older"], "draft": False},
                {"pr": 2, "head": heads["clean"], "draft": True},
                {"pr": 2, "head": heads["older"], "draft": True},
            ])
            self.assertEqual(result["direct_conflicts"], [])
            self.assertEqual(result["status"], "partial")
            self.assertEqual([x["status"] for x in result["older_prs"]], ["conflict", "clean", "head_changed"])
            self.assertEqual(result["older_prs"][0]["additional_paths"], ["shared.txt"])

            git("checkout", "--quiet", "-b", "stacked", heads["older"])
            payload.write_text("stacked change\n")
            git("commit", "-qam", "stacked")
            stacked = git("rev-parse", "HEAD").stdout.decode().strip()
            report = preview(git, base, stacked, [{"pr": 1, "head": heads["older"], "draft": False}])
            self.assertEqual(report["direct_conflicts"], [])
            self.assertEqual(report["older_prs"][0]["additional_paths"], ["shared.txt"])

    def test_invalid_snapshot_is_explicitly_unavailable(self):
        claim = dict(repo="owner/repo", base="a" * 40, head="b" * 40, base_ref="main",
                     pr=5, pr_created_at=None)
        result = review_context(None, claim)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["head"], claim["head"])
