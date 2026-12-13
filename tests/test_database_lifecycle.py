"""Short-lived database handles for the bridge and its read-only cross-checks."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from decisions import DecisionBridge
from feishu_tasks import TaskIngress
from relay import Relay


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "config").mkdir()
        (self.root / "state").mkdir()
        (self.root / "config/rules.json").write_text("{}")
        (self.root / "state/deployment.json").write_text("{}")
        self.relay_file = self.root / "relay.json"
        self.decision_file = self.root / "decision.json"
        self.task_file = self.root / "tasks.json"
        self.relay_cfg = {
            "database": str(self.root / "relay %23?#1.db"),
            "decision_config": str(self.decision_file),
        }
        self.decision_cfg = {
            "root": str(self.root),
            "database": str(self.root / "decisions #1.db"),
            "relay_projects": ["demo"],
            "relay_config": str(self.relay_file),
        }
        self.relay_file.write_text(json.dumps(self.relay_cfg))
        self.decision_file.write_text(json.dumps(self.decision_cfg))
        self.task_file.write_text(json.dumps({"database": str(self.root / "tasks.db")}))
        self.relay = Relay(self.relay_cfg, Mock())
        self.bridge = DecisionBridge(self.decision_file, api=Mock(), lark=Mock())
        self.ingress = TaskIngress(self.task_file, relay=self.relay, lark=Mock())
        self.request = {"relay_job": "demo", "request_id": "approval"}
        self.issue = {"project_id": "demo", "id": "issue"}
        self.job = {
            "issue": "issue",
            "data": json.dumps({"owner_request": self.request, "owner_version": 1}),
        }

    def assert_closed(self, db):
        self.addCleanup(db.close)
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")

    def test_commit_then_close(self):
        for connect in (self.bridge.connect, self.ingress.db):
            with self.subTest(connect=connect):
                with connect() as db:
                    db.execute("CREATE TABLE sample (value)")
                    db.execute("INSERT INTO sample VALUES (1)")
                self.assert_closed(db)
                with connect() as other:
                    row = other.execute("SELECT * FROM sample").fetchone()
                self.assert_closed(other)
                self.assertEqual(row["value"], 1)

    def test_rollback_then_close(self):
        for connect in (self.bridge.connect, self.ingress.db):
            with self.subTest(connect=connect):
                with self.assertRaisesRegex(RuntimeError, "interrupt"):
                    with connect() as db:
                        db.execute("CREATE TABLE sample (value)")
                        db.execute("INSERT INTO sample VALUES (2)")
                        raise RuntimeError("interrupt")
                self.assert_closed(db)
                with connect() as other:
                    self.assertEqual(
                        other.execute("SELECT count(*) FROM sample").fetchone()[0], 0
                    )

    def test_reserved_characters_in_read_only_database_paths(self):
        with self.relay.db() as db:
            db.execute(
                "INSERT INTO jobs(id,issue,state,data) VALUES(?,?,?,?)",
                ("demo", "issue", "owner_wait", self.job["data"]),
            )
        before = {p.name: p.read_bytes() for p in self.root.glob("*.db")}
        files = set(self.root.iterdir())
        self.assertIsNone(self.relay.decision_row(self.job))
        self.bridge.validate_relay_request(self.issue, self.request)
        self.assertEqual(files, set(self.root.iterdir()))
        self.assertEqual(
            before, {p.name: p.read_bytes() for p in self.root.glob("*.db")}
        )

    def test_read_only_checks_close_after_success_or_failed_query(self):
        opened = []
        connect = sqlite3.connect

        def observe(filename, **kwargs):
            self.assertTrue(kwargs["uri"])
            self.assertTrue(filename.endswith("?mode=ro"))
            db = connect(filename, **kwargs)
            opened.append(db)
            return db

        with patch.object(sqlite3, "connect", side_effect=observe):
            self.assertIsNone(self.relay.decision_row(self.job))
            with self.assertRaisesRegex(ValueError, "not_waiting"):
                self.bridge.validate_relay_request(self.issue, self.request)
            self.relay_file.write_text(json.dumps(self.decision_cfg))
            with self.assertRaises(sqlite3.OperationalError):
                self.bridge.validate_relay_request(self.issue, self.request)
        self.assertEqual(len(opened), 3)
        for db in opened:
            self.assert_closed(db)

    def test_missing_files_are_never_created_by_a_read_only_check(self):
        path = self.root / "missing#?.db"
        self.decision_file.write_text(json.dumps({"database": str(path)}))
        self.relay_file.write_text(json.dumps({"database": str(path)}))
        before = set(self.root.iterdir())
        with self.assertRaises(sqlite3.OperationalError):
            self.relay.decision_row(self.job)
        with self.assertRaises(sqlite3.OperationalError):
            self.bridge.validate_relay_request(self.issue, self.request)
        self.assertEqual(set(self.root.iterdir()), before)
