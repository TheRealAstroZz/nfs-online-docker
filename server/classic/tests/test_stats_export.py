from __future__ import annotations

import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from classic.admin.stats import main as stats_main
from common.accounts import SQLiteAccountDatabase


class StatsExportImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        root = Path(self.temporary.name)
        database_path, files_path = root / "accounts.sqlite3", root / "users"
        SQLiteAccountDatabase(database_path, files_path).create_account("Account", "password", persona="Driver")
        self.config = root / "classic.cfg"
        self.config.write_text(f"ACCOUNT_DB={database_path}\nACCOUNT_FILES={files_path}\n", encoding="utf-8")
        self.export = root / "u2.json"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def run_stats(self, *arguments: str) -> str:
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(stats_main(["--config", str(self.config), "--game", "u2", *arguments]), 0)
        return output.getvalue()

    def test_export_reset_import_round_trip(self) -> None:
        self.run_stats("set", "Driver", "drift", "--wins", "7", "--losses", "3", "--skill", "450")
        self.run_stats("export", "--out", str(self.export))
        payload = json.loads(self.export.read_text(encoding="utf-8"))
        self.assertEqual(payload["game"], "underground2")
        self.assertEqual(payload["players"][0]["categories"]["drift"]["wins"], 7)

        self.run_stats("reset-all", "--yes")
        self.assertIn("wins=0", self.run_stats("show", "Driver", "drift"))
        self.assertIn("would import players=1", self.run_stats("import", str(self.export), "--dry-run"))
        self.assertIn("wins=0", self.run_stats("show", "Driver", "drift"))
        self.run_stats("import", str(self.export))
        shown = self.run_stats("show", "Driver", "drift")
        self.assertIn("wins=7", shown)
        self.assertIn("skill=450", shown)

    def test_csv_export(self) -> None:
        self.run_stats("set", "Driver", "circuit", "--wins", "2")
        text = self.run_stats("export", "--format", "csv")
        self.assertTrue(text.startswith("persona,category,rank,wins"))
        self.assertIn("Driver,circuit,1,2,", text)

    def test_unknown_persona_is_skipped(self) -> None:
        self.export.write_text(json.dumps({"format": 1, "game": "underground2", "players": [
            {"persona": "Ghost", "categories": {"circuit": {"wins": 1}}}]}), encoding="utf-8")
        self.assertIn("skipped=1", self.run_stats("import", str(self.export)))


if __name__ == "__main__":
    unittest.main()
