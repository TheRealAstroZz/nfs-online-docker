"""Tests for the player portal (registration, packages, leaderboards)."""

from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "server"))

from portal.app import Portal, Settings  # noqa: E402


class PortalTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        for name in ("config", "clients", "server", "portal"):
            shutil.copytree(ROOT / name, self.tmp / name, symlinks=True)
        (self.tmp / "source" / "client-zig").mkdir(parents=True)
        shutil.copytree(ROOT / "source" / "client-zig" / "LICENSES", self.tmp / "source" / "client-zig" / "LICENSES")
        for directory, asi in (("underground2", "net_u2.asi"), ("most-wanted", "net_mw.asi"), ("carbon", "net_carbon.asi")):
            (self.tmp / "clients" / directory / asi).write_bytes(b"MZ fake")
        os.environ["NFS_APP_ROOT"] = str(self.tmp)
        os.environ.pop("NFS_PORTAL_INVITE_CODE", None)
        self.settings = Settings.load()
        self.portal = Portal(self.settings)
        # The real ASI loader is downloaded at build time (not in git).
        loader = self.tmp / "portal" / "vendor" / "ual"
        loader.mkdir(parents=True, exist_ok=True)
        (loader / "dinput8.dll").write_bytes(b"MZ fake loader")
        self.portal.packages.loader_dir = loader

    def tearDown(self) -> None:
        os.environ.pop("NFS_APP_ROOT", None)
        os.environ.pop("NFS_PORTAL_INVITE_CODE", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def register(self, name: str, password: str = "secret1", password2: str | None = None, **extra: str) -> str:
        fields = {"csrf": self.portal.csrf_token(), "name": name, "password": password,
                  "password2": password if password2 is None else password2, "email": ""}
        fields.update(extra)
        return self.portal.handle_register(fields, "192.168.1.50").decode("utf-8")

    def test_registration_creates_working_account(self) -> None:
        self.assertIn("msg ok", self.register("Driver_1"))
        from common.accounts import SQLiteAccountDatabase

        database = SQLiteAccountDatabase(self.settings.account_db, self.settings.account_files)
        self.assertTrue(database.authenticate("Driver_1", "secret1").accepted)
        self.assertEqual(self.portal.data.account_count(), 1)

    def test_duplicate_name_is_rejected_case_insensitive(self) -> None:
        self.register("Driver")
        self.assertIn("schon vergeben", self.register("driver"))

    def test_invalid_input_is_rejected(self) -> None:
        self.assertIn("msg err", self.register("ab"))
        self.assertIn("msg err", self.register("bad name"))
        self.assertIn("msg err", self.register("<script>"))
        self.assertIn("msg err", self.register("Driver", "abc"))
        self.assertIn("msg err", self.register("Driver", "secret1", "secret2"))
        self.assertEqual(self.portal.data.account_count(), 0)

    def test_csrf_is_required(self) -> None:
        page = self.portal.handle_register(
            {"csrf": "1.bad", "name": "Driver", "password": "secret1", "password2": "secret1"}, "x"
        ).decode()
        self.assertIn("abgelaufen", page)

    def test_invite_code(self) -> None:
        self.settings.invite_code = "lan"
        self.assertIn("Einladungscode", self.register("Driver", code="wrong"))
        self.assertIn("msg ok", self.register("Driver", code="lan"))

    def test_output_is_escaped(self) -> None:
        page = self.register("x<b>y</b>")
        self.assertNotIn("<b>y</b>", page.split("<form")[0].split("</style>")[1])

    def test_download_package_contents(self) -> None:
        built = self.portal.packages.build("carbon")
        self.assertIsNotNone(built)
        name, data = built
        self.assertEqual(name, "NFS Carbon Online.zip")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
            self.assertIn("NFS Carbon Online/dinput8.dll", names)
            self.assertIn("NFS Carbon Online/net_carbon.asi", names)
            self.assertIn("NFS Carbon Online/net_carbon.ini", names)
            self.assertIn("NFS Carbon Online/LIESMICH.txt", names)
        self.assertIsNone(self.portal.packages.build("nfs-world"))

    def test_pages_render_on_empty_install(self) -> None:
        for page in (self.portal.page_home(), self.portal.page_downloads(),
                     self.portal.page_board("u2", None), self.portal.page_board("mw", 2),
                     self.portal.page_board("carbon", None)):
            self.assertIn(b"</html>", page)
        self.assertIsNone(self.portal.page_player("nobody"))

    def test_admin_login_and_news(self) -> None:
        from portal.admin import save_admins

        self.register("Boss")
        self.register("Player")
        data_root = self.tmp / "data"
        self.assertFalse(self.portal.admin.configured())
        save_admins(data_root, ["Boss"])
        cookie, error = self.portal.admin.login("Player", "secret1")
        self.assertIsNone(cookie)
        self.assertIn("kein Portal-Admin", error)
        cookie, _ = self.portal.admin.login("Boss", "wrong")
        self.assertIsNone(cookie)
        cookie, _ = self.portal.admin.login("boss", "secret1")
        self.assertIsNotNone(cookie)
        user = self.portal.admin.user(f"other=1; nfs_admin={cookie}")
        self.assertEqual(user, "Boss")
        self.assertIsNone(self.portal.admin.user(f"nfs_admin={cookie[:-2]}xx"))
        self.assertTrue(self.portal.admin.csrf_ok(user, self.portal.admin.csrf(user)))
        self.assertFalse(self.portal.admin.csrf_ok(user, "nope"))

        self.portal.save_news(user, {"u2": "Turnier <b>heute</b>", "same": "1"})
        self.assertEqual(self.portal.news.get("mw").text, "Turnier <b>heute</b>")
        home = self.portal.page_home().decode()
        self.assertIn("Turnier &lt;b&gt;heute&lt;/b&gt;", home)
        self.assertNotIn("<b>heute</b>", home)

        save_admins(data_root, [])  # revoking rights ends the session
        self.assertIsNone(self.portal.admin.user(f"nfs_admin={cookie}"))

    def test_player_admin_actions(self) -> None:
        from portal.admin import save_admins

        self.register("Boss")
        self.register("Kevin")
        save_admins(self.tmp / "data", ["Boss"])
        players = self.portal.players
        self.assertIn("gesperrt", players.apply("Boss", "ban", "kevin"))
        self.assertTrue(next(r for r in players.rows() if r.name == "Kevin").banned)
        players.apply("Boss", "unban", "Kevin")
        players.apply("Boss", "password", "Kevin", "neu1234")
        from common.accounts import SQLiteAccountDatabase

        database = SQLiteAccountDatabase(self.settings.account_db, self.settings.account_files)
        self.assertTrue(database.authenticate("Kevin", "neu1234").accepted)
        with self.assertRaises(ValueError):
            players.apply("Boss", "ban", "Boss")
        with self.assertRaises(ValueError):
            players.apply("Boss", "password", "Kevin", "a b")
        players.apply("Boss", "admin-on", "Kevin")
        self.assertTrue(next(r for r in players.rows() if r.name == "Kevin").admin)
        page = self.portal.handle_players("Boss", {"action": "admin-off", "name": "Kevin"}).decode()
        self.assertIn("kein Portal-Admin mehr", page)

    def test_diagnose_session_package(self) -> None:
        logs = self.tmp / "logs"
        logs.mkdir()
        (logs / "classic.log").write_text("before session\n", encoding="utf-8")
        diagnose = self.portal.diagnose
        with self.assertRaises(ValueError):
            diagnose.add_upload("Kevin", "net_u2.log", b"x")
        diagnose.start("Boss")
        with (logs / "classic.log").open("a", encoding="utf-8") as handle:
            handle.write("during session\n")
        diagnose.add_upload("Ke vin/../", "../../net_u2.log", b"client line\n")
        with self.assertRaises(ValueError):
            diagnose.add_upload("Kevin", "x.log", bytes(range(256)) * 4)
        (self.tmp / "config" / "server.toml").write_text('IPC_SECRET = "supersecret"\n', encoding="utf-8")
        package = diagnose.finish("Boss", "Kevin fliegt raus", {"check.txt": "ok\n"})
        self.assertIsNone(diagnose.session())
        with zipfile.ZipFile(package.path) as archive:
            names = archive.namelist()
            self.assertEqual(archive.read("server-logs/classic.log"), b"during session\n")
            self.assertIn(b"<redacted>", archive.read("config/server.toml"))
            self.assertNotIn(b"supersecret", archive.read("config/server.toml"))
            self.assertIn(b"Kevin fliegt raus", archive.read("NOTIZEN.txt"))
        uploads = [name for name in names if name.startswith("client-logs/")]
        self.assertEqual(len(uploads), 1)
        self.assertNotIn("..", uploads[0].split("/", 1)[1].replace("..log", ""))
        self.assertIsNotNone(diagnose.package_path(package.path.name))
        self.assertIsNone(diagnose.package_path("../secret.zip"))

    def test_multipart_upload(self) -> None:
        self.portal.diagnose.start("Boss")
        boundary = "XYZ"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"player\"\r\n\r\nKevin\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"net_mw.log\"\r\n"
                f"Content-Type: text/plain\r\n\r\nhello log\r\n--{boundary}--\r\n").encode()
        page = self.portal.handle_upload(f"multipart/form-data; boundary={boundary}", body, "1.2.3.4").decode()
        self.assertIn("angekommen", page)
        self.assertEqual(self.portal.diagnose.session().uploads[0]["player"], "Kevin")

    def test_setup_wizard_flow(self) -> None:
        from unittest import mock

        from portal import setup as portal_setup

        self.assertTrue(self.portal.setup_needed())
        code = portal_setup.setup_token(self.tmp)
        self.assertRegex(code, r"^[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$")
        cookie_header = self.portal.setup_cookie().split(";")[0]
        self.assertTrue(self.portal.setup_cookie_ok(cookie_header))
        self.assertFalse(self.portal.setup_cookie_ok("nfs_setup=forged"))

        fields = {"host_choice": "custom", "host_custom": "http://bad:80", "game_u2": "1",
                  "registration": "open", "title": "LAN", "admin_name": "Boss",
                  "admin_password": "secret1", "admin_password2": "secret1"}
        page, cookie = self.portal.handle_setup(fields, "192.168.1.20:20980")
        self.assertIsNone(cookie)
        self.assertIn("ohne http", page.decode())

        fields.update(host_choice="192.168.1.20", registration="code", invite_code="lan26")
        with mock.patch.object(portal_setup, "apply_server_settings", return_value=(True, "ok")) as apply:
            page, cookie = self.portal.handle_setup(fields, "192.168.1.20:20980")
        self.assertIsNotNone(cookie, page.decode()[-500:])
        apply.assert_called_once()
        self.assertEqual(apply.call_args.args[1:], ("192.168.1.20", ["u2"]))
        self.assertFalse(self.portal.setup_needed())
        self.assertEqual(self.portal.admin.user(f"nfs_admin={cookie}"), "Boss")
        self.assertEqual(self.settings.public_host, "192.168.1.20")
        self.assertEqual(self.settings.registration_mode, "code")
        self.assertEqual(self.settings.invite_code, "lan26")
        self.assertEqual(self.settings.title, "LAN")
        self.assertFalse((self.tmp / "data" / "setup-code.txt").exists())
        reloaded = Settings.load()
        self.assertEqual((reloaded.public_host, reloaded.default_games), ("192.168.1.20", ("u2",)))

    def test_admin_server_settings_validation(self) -> None:
        from unittest import mock

        from portal import setup as portal_setup
        from portal.admin import save_admins

        self.register("Boss")
        save_admins(self.tmp / "data", ["Boss"])
        base = {"host_choice": "custom", "host_custom": "nfs.example.com", "registration": "open", "title": "X"}
        page = self.portal.handle_admin_server("Boss", dict(base), None).decode()
        self.assertIn("Mindestens ein Spiel", page)
        with mock.patch.object(portal_setup, "apply_server_settings", return_value=(True, "")) as apply, \
                mock.patch.object(portal_setup, "request_restart", return_value=True):
            page = self.portal.handle_admin_server("Boss", dict(base, game_carbon="1"), None).decode()
        self.assertIn("refresh", page)
        apply.assert_called_once()
        self.assertEqual(self.portal.packages.host, "nfs.example.com")
        # unchanged host/games: saved without restart
        with mock.patch.object(portal_setup, "apply_server_settings") as apply:
            page = self.portal.handle_admin_server("Boss", dict(base, game_carbon="1", title="Neu"), None).decode()
        apply.assert_not_called()
        self.assertIn("Einstellungen gespeichert", page)
        self.assertEqual(self.settings.title, "Neu")

    def test_host_validation(self) -> None:
        from portal.setup import validate_host

        self.assertEqual(validate_host(" 192.168.0.5 "), "192.168.0.5")
        self.assertEqual(validate_host("nfs.example.com"), "nfs.example.com")
        for bad in ("", "0.0.0.0", "::1", "a b", "host:1234", "http://x", "-bad-.com"):
            with self.assertRaises(ValueError, msg=bad):
                validate_host(bad)


if __name__ == "__main__":
    unittest.main()
