from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path

from common import maintenance
from common.accounts import SQLiteAccountDatabase


class MaintenanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.data = self.root / "data"
        (self.root / "config").mkdir()
        (self.root / "config" / "server.toml").write_text("[server]\n", encoding="utf-8")
        self.database = SQLiteAccountDatabase(self.data / "accounts.sqlite3", self.data / "users")
        self.database.create_account("Alice", "secret1")
        (self.data / "carbon").mkdir(parents=True, exist_ok=True)
        (self.data / "carbon" / "social.json").write_text('{"a": 1}', encoding="utf-8")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def backup(self, label: str = "manual"):
        return maintenance.create_backup(self.root, self.data, label=label,
                                         config_file=self.root / "config" / "server.toml")

    def test_backup_contains_consistent_database_and_manifest(self) -> None:
        info = self.backup("test")
        self.assertTrue(info.path.name.endswith("-test.zip"))
        with zipfile.ZipFile(info.path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            names = archive.namelist()
        self.assertIn("files/data/accounts.sqlite3", names)
        self.assertIn("files/config/server.toml", names)
        self.assertTrue(all(item["ok"] for item in manifest["integrity"]))
        maintenance.verify_backup(info.path)

    def test_restore_returns_previous_state_and_keeps_safety_copy(self) -> None:
        info = self.backup()
        self.database.create_account("Bob", "secret1")
        safety = maintenance.restore_backup(self.root, self.data, info.path)
        names = [account.account_name for account in self.database.accounts()]
        self.assertEqual(names, ["Alice"])
        self.assertIsNotNone(safety)
        self.assertTrue(safety.path.is_file())
        self.assertEqual(json.loads((self.data / "carbon" / "social.json").read_text()), {"a": 1})

    def test_tampered_backup_is_rejected(self) -> None:
        info = self.backup()
        tampered = info.path.with_name("tampered.zip")
        with zipfile.ZipFile(info.path) as source, zipfile.ZipFile(tampered, "w") as target:
            for item in source.infolist():
                data = source.read(item)
                if item.filename.endswith("social.json"):
                    data = b'{"a": 2}'
                target.writestr(item, data)
        with self.assertRaises(maintenance.MaintenanceError):
            maintenance.verify_backup(tampered)

    def test_auto_backups_are_pruned_manual_kept(self) -> None:
        manual = self.backup("manual")
        for _ in range(4):
            maintenance.create_backup(self.root, self.data, label="auto-start", keep_auto=2)
        labels = [item.label for item in maintenance.list_backups(self.data)]
        self.assertEqual(labels.count("auto-start"), 2)
        self.assertTrue(manual.path.is_file())

    def test_staged_restore(self) -> None:
        info = self.backup()
        maintenance.stage_restore(self.data, info.path)
        self.assertIsNotNone(maintenance.pending_restore(self.data))

    def test_integrity_check_detects_damage(self) -> None:
        results = maintenance.check_data(self.data)
        self.assertTrue(all(result.ok for result in results))
        (self.data / "carbon" / "social.json").write_text("{broken", encoding="utf-8")
        broken = self.data / "broken.sqlite3"
        broken.write_bytes(b"SQLite format 3\x00" + b"\x00" * 200)
        results = {r.path.name: r for r in maintenance.check_data(self.data)}
        self.assertFalse(results["social.json"].ok)
        self.assertFalse(results["broken.sqlite3"].ok)
        self.assertTrue(results["accounts.sqlite3"].ok)

    def test_foreign_key_problem_is_reported(self) -> None:
        connection = sqlite3.connect(self.data / "accounts.sqlite3")
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("DELETE FROM accounts")
        connection.commit()
        connection.close()
        result = maintenance.check_sqlite(self.data / "accounts.sqlite3")
        self.assertFalse(result.ok)
        self.assertTrue(any("foreign key" in line for line in result.details))


if __name__ == "__main__":
    unittest.main()
