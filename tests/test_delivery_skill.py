import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.check_delivery_skill import (
    DEFAULT_SOURCE, MAX_CHARACTERS, MAX_DESCRIPTION, main, validate,
)


class DeliverySkillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = DEFAULT_SOURCE.read_text(encoding="utf-8")

    def invoke(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(list(args))
        return code, json.loads(output.getvalue())

    def test_repository_template_is_valid(self):
        self.assertEqual(validate(self.template), [])

    def test_character_budget_counts_unicode_and_includes_frontmatter(self):
        exact = self.template + "中" * (MAX_CHARACTERS - len(self.template))
        self.assertEqual(validate(exact), [])
        self.assertTrue(any("budget" in error for error in validate(exact + "中")))

    def test_frontmatter_missing_unclosed_wrong_identity_and_duplicates(self):
        cases = [self.template.split("---", 2)[2], self.template.replace("---", "", 2),
                 self.template.replace("name: pr-delivery", "name: unrelated"),
                 self.template.replace("description:", "name: duplicate\ndescription:", 1)]
        for content in cases:
            with self.subTest(content=content[:50]):
                self.assertTrue(validate(content))

    def test_missing_empty_oversized_and_non_scalar_description(self):
        line = next(line for line in self.template.splitlines() if line.startswith("description:"))
        for replacement in ("", "description: ", "description: true", "description: [bad]",
                            "description: |\n  block", "description: 'unclosed",
                            "description: 123", "description: True", "description: - list",
                            "description: invalid:", "description: <placeholder>",
                            'description: "escaped\\nnewline"',
                            "description: " + "中" * (MAX_DESCRIPTION + 1)):
            with self.subTest(replacement=replacement[:40]):
                self.assertTrue(validate(self.template.replace(line, replacement)))

    def test_json_quoted_frontmatter_and_crlf(self):
        line = next(line for line in self.template.splitlines() if line.startswith("description:"))
        content = self.template.replace(line, 'description: "Chinese: 中文 # literal"')
        self.assertEqual(validate(content.replace("\n", "\r\n")), [])

    def test_receipt_fields_need_unique_typed_explanations(self):
        for field in ("issue", "repository", "pr", "base_ref", "head_ref", "head", "ready", "standalone"):
            row = next(line for line in self.template.splitlines() if line.startswith(f"| `{field}` |"))
            constraint = row.split("|")[2].strip()
            for replacement in ("", row + "\n" + row, row.replace(constraint, "wrong", 1),
                                f"| `{field}` | {constraint} | |"):
                with self.subTest(field=field, replacement=replacement):
                    self.assertTrue(validate(self.template.replace(row, replacement)))

    def test_fenced_schema_is_not_a_field_description(self):
        row = next(line for line in self.template.splitlines() if line.startswith("| `issue` |"))
        self.assertTrue(validate(self.template.replace(row, "```\n" + row + "\n```")))

    def test_default_check_is_read_only(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "template.md"
            source.write_text(self.template, encoding="utf-8")
            before = source.stat()
            with patch("tools.check_delivery_skill.sync_local") as sync:
                code, report = self.invoke("--source", str(source))
            sync.assert_not_called()
            self.assertEqual(code, 0)
            self.assertTrue(report["valid"])
            self.assertFalse(report["synced"])
            self.assertEqual(source.stat().st_mtime_ns, before.st_mtime_ns)
            self.assertEqual(list(Path(directory).iterdir()), [source])

    def test_optional_local_sync_is_exact_and_idempotent(self):
        with TemporaryDirectory() as directory:
            target = Path(directory) / "SKILL.md"
            target.write_text("old local skill", encoding="utf-8")
            code, report = self.invoke("--sync-to", str(target))
            self.assertEqual(code, 0)
            self.assertTrue(report["synced"])
            self.assertEqual(target.read_text(encoding="utf-8"), self.template)
            before = target.stat().st_mtime_ns
            code, report = self.invoke("--sync-to", str(target))
            self.assertEqual(code, 0)
            self.assertFalse(report["synced"])
            self.assertEqual(target.stat().st_mtime_ns, before)
            self.assertEqual(list(Path(directory).iterdir()), [target])

    def test_invalid_template_never_overwrites_target_or_leaks_content(self):
        with TemporaryDirectory() as directory:
            source, target = Path(directory) / "invalid.md", Path(directory) / "SKILL.md"
            source.write_text("synthetic-private-marker", encoding="utf-8")
            target.write_text("preserve", encoding="utf-8")
            code, report = self.invoke("--source", str(source), "--sync-to", str(target))
            self.assertEqual(code, 1)
            self.assertFalse(report["synced"])
            self.assertEqual(target.read_text(), "preserve")
            self.assertNotIn("synthetic-private-marker", json.dumps(report))

    def test_missing_unreadable_and_invalid_utf8_source(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "missing.md"
            self.assertEqual(self.invoke("--source", str(source))[0], 1)
            source.write_bytes(b"\xff")
            self.assertEqual(self.invoke("--source", str(source))[0], 1)
            with patch.object(Path, "read_text", side_effect=PermissionError):
                self.assertEqual(self.invoke()[0], 1)

    def test_sync_rejects_wrong_name_symlink_and_missing_directory(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "preserve.md"
            destination.write_text("preserve")
            link = root / "SKILL.md"
            link.symlink_to(destination)
            for target in (destination, link, root / "absent" / "SKILL.md"):
                self.assertEqual(self.invoke("--sync-to", str(target))[0], 1)
            self.assertEqual(destination.read_text(), "preserve")

    def test_atomic_sync_failure_preserves_old_file_and_cleans_temporary(self):
        with TemporaryDirectory() as directory:
            target = Path(directory) / "SKILL.md"
            target.write_text("preserve")
            with patch("tools.check_delivery_skill.os.replace", side_effect=OSError):
                self.assertEqual(self.invoke("--sync-to", str(target))[0], 1)
            self.assertEqual(target.read_text(), "preserve")
            self.assertEqual(list(Path(directory).iterdir()), [target])


if __name__ == "__main__":
    unittest.main()
