"""NFS Online player portal (stdlib only).

Run from the package root:  python -m portal
Configuration comes from config/server.toml (paths, public host) and a few
environment variables:

  NFS_PORTAL_LISTEN        host:port to listen on        (default 0.0.0.0:20980)
  NFS_PORTAL_TITLE         site title                    (default "NFS Online")
  NFS_PORTAL_INVITE_CODE   if set, required to register  (default: open)
  NFS_PORTAL_REGISTRATION  "off" disables registration   (default: on)
  NFS_PUBLIC_HOST          overrides PUBLIC_HOST from server.toml
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from portal.data import (
    CARBON, MW, MW_CATEGORIES, U2, U2_CATEGORIES, PortalData,
)
from portal import setup as portal_setup
from portal.admin import AdminSessions, load_admins, load_secret, save_admins
from portal.manage import Diagnose, PlayerAdmin, parse_multipart
from portal.downloads import PACKAGES, PackageBuilder

log = logging.getLogger("portal")

# AGPL-3.0 section 13: offer the source of exactly this (modified) version.
SOURCE_URL = os.environ.get("NFS_SOURCE_URL", "https://github.com/TheRealAstroZz/nfs-online-docker")
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{3,15}$")
PASSWORD_RE = re.compile(r"^[\x21-\x7e]{4,15}$")  # printable ASCII, no spaces
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")
SHORT_TO_GAME = {"u2": U2, "mw": MW, "carbon": CARBON}
GAME_TO_SHORT = {value: key for key, value in SHORT_TO_GAME.items()}
GAME_TITLES = {
    "u2": ("Underground 2", "NFS Underground 2"),
    "mw": ("Most Wanted", "NFS Most Wanted"),
    "carbon": ("Carbon", "NFS Carbon"),
}


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #

def _read_toml(root: Path, path: Path) -> dict:
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    try:
        import tomllib  # Python 3.11+

        return tomllib.loads(text)
    except ImportError:  # Python 3.10: the server's own TOML subset parser
        server_root = str(root / "server")
        if server_root not in sys.path:
            sys.path.append(server_root)
        from common.config import _parse_toml_compat

        return _parse_toml_compat(text, path=path)


@dataclass
class Settings:
    app_root: Path
    account_db: Path
    account_files: Path
    carbon_db: Path
    public_host: str
    default_games: tuple[str, ...]
    listen_host: str
    listen_port: int
    title: str
    invite_code: str
    registration: bool
    auth_failure_limit: int = 5
    auth_lockout_seconds: float = 300.0
    busy_timeout_ms: int = 5000
    secret: bytes = field(default_factory=lambda: secrets.token_bytes(32))

    @classmethod
    def load(cls) -> "Settings":
        root = Path(os.environ.get("NFS_APP_ROOT") or Path(__file__).resolve().parent.parent)
        config_file = root / "config" / "server.toml"
        raw = _read_toml(root, config_file)
        server = raw.get("server", {})

        def resolve(value: str, default: str) -> Path:
            path = Path(value or default)
            return path if path.is_absolute() else (root / path)

        listen = os.environ.get("NFS_PORTAL_LISTEN", "0.0.0.0:20980").strip()
        host, _, port = listen.rpartition(":")
        games = server.get("DEFAULT_GAMES", ["u2", "mw", "carbon"])
        if isinstance(games, str):
            games = [item.strip() for item in games.split(",")]
        env_games = os.environ.get("NFS_GAMES", "").strip()
        if env_games:
            games = ["u2", "mw", "carbon"] if env_games == "all" else [g.strip() for g in env_games.split(",")]
        settings = cls(
            app_root=root,
            account_db=resolve(server.get("ACCOUNT_DB", ""), "data/accounts.sqlite3"),
            account_files=resolve(server.get("ACCOUNT_FILES", ""), "data/users"),
            carbon_db=root / "data" / "carbon" / "progression.sqlite3",
            public_host=(os.environ.get("NFS_PUBLIC_HOST") or server.get("PUBLIC_HOST") or "127.0.0.1").strip(),
            default_games=tuple(g for g in games if g in PACKAGES),
            listen_host=host or "0.0.0.0",
            listen_port=int(port or 20980),
            title=os.environ.get("NFS_PORTAL_TITLE", "NFS Online").strip() or "NFS Online",
            invite_code=os.environ.get("NFS_PORTAL_INVITE_CODE", "").strip(),
            registration=os.environ.get("NFS_PORTAL_REGISTRATION", "on").strip().casefold()
            not in {"off", "false", "0", "no"},
            auth_failure_limit=int(server.get("AUTH_FAILURE_LIMIT", 5)),
            auth_lockout_seconds=float(server.get("AUTH_LOCKOUT_SECONDS", 300)),
            busy_timeout_ms=int(server.get("ACCOUNT_SQLITE_BUSY_TIMEOUT_MS", 5000)),
        )
        settings.apply_overrides(portal_setup.load(root))
        return settings

    def apply_overrides(self, values: dict) -> None:
        """Settings chosen in the web interface win over docker-compose defaults."""

        if values.get("public_host"):
            self.public_host = str(values["public_host"])
        if values.get("games"):
            self.default_games = tuple(g for g in values["games"] if g in PACKAGES)
        if values.get("title"):
            self.title = str(values["title"])
        mode = values.get("registration")
        if mode in portal_setup.REGISTRATION_MODES:
            self.registration = mode != "off"
            self.invite_code = str(values.get("invite_code", "")) if mode == "code" else ""

    @property
    def registration_mode(self) -> str:
        if not self.registration:
            return "off"
        return "code" if self.invite_code else "open"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def e(value: object) -> str:
    return html.escape(str(value), quote=True)


def ago(timestamp: float) -> str:
    seconds = max(0, int(time.time() - timestamp))
    if seconds < 60:
        return "gerade eben"
    if seconds < 3600:
        return f"vor {seconds // 60} Min."
    if seconds < 86400:
        return f"vor {seconds // 3600} Std."
    return time.strftime("%d.%m.%Y", time.localtime(timestamp))


def fmt_int(value: float) -> str:
    return f"{int(round(value)):,}".replace(",", ".")


class RateLimiter:
    def __init__(self, limit: int, window: float) -> None:
        self.limit = limit
        self.window = window
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if now - t < self.window]
            if len(hits) >= self.limit:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            return True


class ServiceStatus:
    """Which games run, read from the launcher's runtime/services.json."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @staticmethod
    def _alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except (OSError, ValueError):
            return False

    def games(self) -> dict[str, str]:
        """Return {"u2"|"mw"|"carbon": "online"|"offline"|"disabled"}."""

        path = self.settings.app_root / "runtime" / "services.json"
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        services = state.get("services", {}) if isinstance(state, dict) else {}
        enabled = state.get("games") or list(self.settings.default_games)
        alive = {name for name, pid in services.items() if self._alive(int(pid))}
        result = {}
        for game in ("u2", "mw", "carbon"):
            if game not in enabled:
                result[game] = "disabled"
            elif (game == "carbon" and "carbon" in alive) or (game != "carbon" and "classic" in alive):
                result[game] = "online"
            else:
                result[game] = "offline"
        return result


# --------------------------------------------------------------------------- #
# Account creation
# --------------------------------------------------------------------------- #

class Registrar:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        try:
            from common import accounts  # already importable (tests, PYTHONPATH)
        except ImportError:
            server_root = str(settings.app_root / "server")
            if server_root not in sys.path:
                sys.path.insert(0, server_root)
            from common import accounts

        self._accounts = accounts
        self._lock = threading.Lock()

    def _database(self):
        return self._accounts.SQLiteAccountDatabase(
            self.settings.account_db,
            self.settings.account_files,
            failure_limit=self.settings.auth_failure_limit,
            lockout_seconds=self.settings.auth_lockout_seconds,
            busy_timeout_ms=self.settings.busy_timeout_ms,
        )

    def authenticate(self, name: str, password: str) -> tuple[bool, str, str]:
        result = self._database().authenticate(name, password)
        return bool(result.accepted), str(result.account_name or ""), str(result.reason)

    def create(self, name: str, password: str, email: str) -> None:
        module = self._accounts
        database = module.SQLiteAccountDatabase(
            self.settings.account_db,
            self.settings.account_files,
            failure_limit=self.settings.auth_failure_limit,
            lockout_seconds=self.settings.auth_lockout_seconds,
            busy_timeout_ms=self.settings.busy_timeout_ms,
        )
        with self._lock:
            if email and database.is_email_blocked(email):
                raise ValueError("Diese E-Mail-Adresse ist gesperrt.")
            try:
                account = database.create_account(name, password, persona=name, email=email)
            except module.SharedAccountExistsError as exc:
                raise ValueError("Dieser Name ist schon vergeben.") from exc
            except module.SharedPersonaExistsError as exc:
                raise ValueError("Dieser Name ist schon vergeben.") from exc
            except module.SharedAccountError as exc:
                raise ValueError(f"Account konnte nicht angelegt werden: {exc}") from exc
            database.ensure_directories(account)


# --------------------------------------------------------------------------- #
# HTML
# --------------------------------------------------------------------------- #

STYLE = """
:root{--bg:#0b0c10;--panel:#14161d;--panel2:#1b1e27;--line:#2a2e3a;--text:#e8eaf0;--mute:#8b90a0;
--u2:#b45cff;--mw:#ffb31a;--carbon:#ff5b24;--ok:#3ddc84;--bad:#ff4d5e;--acc:#36d1ff}
*{box-sizing:border-box}html{background:var(--bg)}
body{margin:0;color:var(--text);font:15px/1.5 "Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
background:radial-gradient(1200px 500px at 80% -10%,#1d2240 0,transparent 60%),
radial-gradient(900px 400px at -10% 10%,#2a1630 0,transparent 55%),var(--bg);min-height:100vh}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:1180px;margin:0 auto;padding:0 20px}
header{border-bottom:1px solid var(--line);background:rgba(11,12,16,.75);backdrop-filter:blur(8px);position:sticky;top:0;z-index:5}
header .wrap{display:flex;align-items:center;gap:28px;height:62px}
.logo{font:900 italic 24px/1 "Arial Black",Impact,sans-serif;letter-spacing:.04em;text-transform:uppercase;color:#fff}
.logo span{color:var(--acc)}
nav{display:flex;gap:4px;flex-wrap:wrap}nav a{color:var(--mute);padding:8px 12px;border-radius:6px;font-weight:600}
nav a:hover,nav a.on{color:#fff;background:var(--panel2);text-decoration:none}
h1,h2,h3{font-family:"Arial Black",Impact,sans-serif;font-style:italic;text-transform:uppercase;letter-spacing:.02em;margin:0}
h1{font-size:44px;line-height:1.05}h2{font-size:22px;margin-bottom:14px}h3{font-size:18px}
.hero{padding:42px 0 26px;display:grid;grid-template-columns:1.4fr 1fr;gap:28px;align-items:end}
.hero p{color:var(--mute);max-width:560px;margin:12px 0 0}
.chip{display:inline-flex;align-items:center;gap:8px;background:var(--panel2);border:1px solid var(--line);
padding:6px 12px;border-radius:999px;font-family:ui-monospace,Consolas,monospace;font-size:14px}
.kpis{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.kpi b{display:block;font:900 italic 30px/1.1 "Arial Black",Impact,sans-serif}.kpi small{color:var(--mute)}
.games{display:grid;grid-template-columns:repeat(3,1fr);gap:18px;margin:8px 0 34px}
.card{background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:14px;
padding:20px;position:relative;overflow:hidden;display:flex;flex-direction:column;gap:14px}
.card:before{content:"";position:absolute;inset:0 0 auto 0;height:4px;background:var(--c)}
.card:after{content:"";position:absolute;right:-60px;top:-60px;width:180px;height:180px;border-radius:50%;
background:var(--c);opacity:.08;filter:blur(10px)}
.card.u2{--c:var(--u2)}.card.mw{--c:var(--mw)}.card.carbon{--c:var(--carbon)}
.card .top{display:flex;justify-content:space-between;align-items:center;gap:10px}
.card .sub{color:var(--mute);font-size:13px;margin-top:2px}
.st{font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;display:inline-flex;align-items:center;gap:6px;white-space:nowrap}
.st i{width:9px;height:9px;border-radius:50%;background:var(--mute);display:inline-block}
.st.online i{background:var(--ok);box-shadow:0 0 10px var(--ok)}.st.offline i{background:var(--bad)}
.st.online{color:var(--ok)}.st.offline{color:var(--bad)}.st.disabled{color:var(--mute)}
.mini{width:100%;border-collapse:collapse;font-size:14px}.mini td{padding:6px 0;border-bottom:1px solid var(--line)}
.mini td:first-child{width:28px;color:var(--mute);font-weight:700}.mini td:last-child{text-align:right;font-variant-numeric:tabular-nums}
.empty{color:var(--mute);font-size:14px;padding:8px 0}
.btns{display:flex;gap:10px;flex-wrap:wrap;margin-top:auto}
.btn{display:inline-block;padding:10px 18px;font-weight:800;text-transform:uppercase;letter-spacing:.04em;font-size:13px;
border-radius:4px;transform:skewX(-10deg);border:1px solid var(--line);color:#fff;background:var(--panel2);cursor:pointer}
.btn>span{display:inline-block;transform:skewX(10deg)}.btn:hover{text-decoration:none;filter:brightness(1.15)}
.btn.p{background:var(--c,var(--acc));border-color:transparent;color:#0b0c10}
.btn.dis{opacity:.4;pointer-events:none}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:18px;margin-bottom:34px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:20px}
.steps{display:grid;grid-template-columns:repeat(3,1fr);gap:18px;margin-bottom:34px}
.step{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px 20px}
.step>b{font:900 italic 34px/1 "Arial Black",Impact,sans-serif;color:var(--acc);opacity:.9}
.step p{color:var(--mute);margin:8px 0 0;font-size:14px}
.list{list-style:none;margin:0;padding:0}.list li{display:flex;justify-content:space-between;gap:10px;padding:8px 0;border-bottom:1px solid var(--line)}
.tag{font-size:11px;font-weight:800;text-transform:uppercase;padding:2px 8px;border-radius:4px;color:#0b0c10}
.tag.u2{background:var(--u2)}.tag.mw{background:var(--mw)}.tag.carbon{background:var(--carbon)}
.muted{color:var(--mute)}
table.board{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
.board th{text-align:left;color:var(--mute);font-size:12px;text-transform:uppercase;letter-spacing:.06em;padding:10px 12px;border-bottom:1px solid var(--line)}
.board td{padding:11px 12px;border-bottom:1px solid var(--line)}.board tr:hover td{background:var(--panel2)}
.board td.n,.board th.n{text-align:right}.board .pos{font:900 italic 18px "Arial Black",Impact,sans-serif;width:56px}
.board tr.g1 .pos{color:#ffd54a}.board tr.g2 .pos{color:#cfd6e4}.board tr.g3 .pos{color:#e09a5b}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin:6px 0 16px}
.tabs a{padding:7px 14px;border-radius:999px;background:var(--panel2);border:1px solid var(--line);color:var(--mute);font-weight:700;font-size:13px}
.tabs a.on{background:var(--c);color:#0b0c10;border-color:transparent}.tabs a:hover{text-decoration:none;color:#fff}
.card .board td,.card .board th{padding:8px 6px}
.page{padding:34px 0 50px}.page.u2{--c:var(--u2)}.page.mw{--c:var(--mw)}.page.carbon{--c:var(--carbon)}
.form{max-width:520px}.form label{display:block;font-weight:700;margin:14px 0 6px}
.form input{width:100%;padding:12px 14px;border-radius:8px;border:1px solid var(--line);background:#0f1117;color:var(--text);font-size:15px}
.form input:focus{outline:2px solid var(--acc);border-color:transparent}
.form .hint{color:var(--mute);font-size:13px;margin-top:4px}
.msg{padding:14px 16px;border-radius:10px;margin:16px 0;border:1px solid}
.msg.err{background:rgba(255,77,94,.08);border-color:rgba(255,77,94,.4);color:#ffb3bb}
.msg.ok{background:rgba(61,220,132,.08);border-color:rgba(61,220,132,.4);color:#b7f5d2}
code{font-family:ui-monospace,Consolas,monospace;background:var(--panel2);padding:2px 6px;border-radius:4px}
.newsbox{background:#0d1a2b;border:2px solid #3b6fb0;border-radius:6px;padding:0;overflow:hidden;font-family:Verdana,Tahoma,sans-serif}
.newsbox .bar{background:linear-gradient(#2d5f9e,#1c3f6e);padding:6px 12px;font-weight:700;font-size:13px;letter-spacing:.05em}
.newsbox .txt{padding:14px 16px;white-space:pre-wrap;font-size:14px;line-height:1.55;min-height:90px;color:#dfe9f7}
.newsgrid{display:grid;grid-template-columns:1fr 1fr;gap:18px;margin-bottom:34px}
textarea{width:100%;min-height:190px;padding:12px 14px;border-radius:8px;border:1px solid var(--line);background:#0f1117;color:var(--text);
font:14px/1.5 ui-monospace,Consolas,monospace;resize:vertical}
textarea:focus{outline:2px solid var(--acc);border-color:transparent}
form:has(input[name=same]:checked) #box-mw{display:none}
.mini-btn{background:var(--panel2);border:1px solid var(--line);color:var(--text);padding:5px 10px;border-radius:6px;font-size:12px;font-weight:700;cursor:pointer;margin:2px}
.mini-btn:hover{filter:brightness(1.3)}.mini-btn.bad{color:#ffb3bb;border-color:rgba(255,77,94,.4)}
.mini-in{background:#0f1117;border:1px solid var(--line);color:var(--text);padding:5px 8px;border-radius:6px;font-size:12px;width:130px}
.acts{white-space:nowrap}
.choice{display:flex !important;gap:10px;align-items:flex-start;font-weight:400 !important;margin:8px 0 !important;cursor:pointer}
.choice input{width:auto !important;margin-top:4px}
.steps1{display:grid;gap:16px}.steps1 h3{margin-bottom:8px}
.form input[type=file]{padding:9px}
.adminbar{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
footer{border-top:1px solid var(--line);color:var(--mute);font-size:13px;padding:22px 0 30px}
@media(max-width:900px){.newsgrid{grid-template-columns:1fr}header{position:static}header .wrap{height:auto;flex-wrap:wrap;gap:8px;padding-top:14px;padding-bottom:10px}nav a{padding:6px 9px}
.hero,.cols,.steps,.games{grid-template-columns:1fr}h1{font-size:34px}.kpis{grid-template-columns:repeat(3,1fr)}
.board .hide{display:none}}
"""


def layout(settings: Settings, title: str, body: str, active: str = "") -> bytes:
    def nav(href: str, label: str, key: str) -> str:
        return f'<a href="{href}" class="{"on" if key == active else ""}">{e(label)}</a>'

    links = "".join((
        nav("/", "Dashboard", "home"),
        nav("/registrieren", "Account erstellen", "register") if settings.registration else "",
        nav("/downloads", "Downloads", "downloads"),
        nav("/rangliste/u2", "U2", "u2"),
        nav("/rangliste/mw", "Most Wanted", "mw"),
        nav("/rangliste/carbon", "Carbon", "carbon"),
    ))
    page = f"""<!DOCTYPE html>
<html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)} · {e(settings.title)}</title><style>{STYLE}</style></head>
<body><header><div class="wrap"><a class="logo" href="/">{e(settings.title.split(" ")[0])}<span>{e(" " + " ".join(settings.title.split(" ")[1:]) if " " in settings.title else "")}</span></a>
<nav>{links}</nav></div></header>
<main class="wrap">{body}</main>
<footer><div class="wrap">Server: <code>{e(settings.public_host)}</code> · Community-Server, nicht mit Electronic Arts verbunden ·
basiert auf <a href="https://github.com/moio9/NFS-Online-Server">NFS-Online-Server von moio9</a> ·
<a href="{SOURCE_URL}">Quellcode</a> (AGPL-3.0){e(_version_suffix(settings))} · <a href="/admin">Admin</a></div></footer>
</body></html>"""
    return page.encode("utf-8")


def _version_suffix(settings: Settings) -> str:
    marker = settings.app_root / "docker" / "VERSION"
    try:
        return " · Version " + marker.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def status_badge(state: str) -> str:
    label = {"online": "Online", "offline": "Offline", "disabled": "Deaktiviert"}[state]
    return f'<span class="st {state}"><i></i>{label}</span>'


# --------------------------------------------------------------------------- #
# Application
# --------------------------------------------------------------------------- #

class Portal:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.data = PortalData(settings.account_db, settings.carbon_db)
        self.status = ServiceStatus(settings)
        self.packages = PackageBuilder(
            settings.app_root, Path(__file__).resolve().parent / "vendor" / "ual", settings.public_host
        )
        self.registrar = Registrar(settings)
        from common.news import NewsStore  # needs server/ on sys.path (Registrar)

        self.news = NewsStore(settings.app_root / "data" / "news.json")
        data_root = settings.app_root / "data"
        self.admin = AdminSessions(load_secret(data_root), data_root, self.registrar.authenticate)
        self.players = PlayerAdmin(self.registrar._database, data_root, self.data.online_players,
                                   load_admins, save_admins)
        self.diagnose = Diagnose(settings.app_root, settings.account_db, _version_suffix(settings).replace(" · Version ", ""))
        self.upload_limit = RateLimiter(limit=10, window=3600)
        self.register_limit = RateLimiter(limit=int(os.environ.get("NFS_PORTAL_REGISTER_LIMIT", "20")), window=3600)
        self.download_limit = RateLimiter(limit=60, window=3600)
        self.login_limit = RateLimiter(limit=20, window=900)

    # ---- CSRF ---------------------------------------------------------- #
    def csrf_token(self) -> str:
        stamp = str(int(time.time()))
        mac = hmac.new(self.settings.secret, stamp.encode(), hashlib.sha256).hexdigest()[:32]
        return f"{stamp}.{mac}"

    def csrf_ok(self, token: str) -> bool:
        stamp, _, mac = token.partition(".")
        if not stamp.isdigit() or abs(time.time() - int(stamp)) > 3600:
            return False
        expected = hmac.new(self.settings.secret, stamp.encode(), hashlib.sha256).hexdigest()[:32]
        return hmac.compare_digest(expected, mac)

    # ---- pages --------------------------------------------------------- #
    def top_rows(self, game: str, limit: int = 3) -> list[tuple[str, str]]:
        if game == "carbon":
            return [(r.persona, f"{fmt_int(r.skill)} Skill") for r in self.data.carbon_leaderboard(limit=limit)]
        category = 0 if game == "mw" else 0
        return [(r.persona, f"{fmt_int(r.rep)} REP")
                for r in self.data.classic_leaderboard(SHORT_TO_GAME[game], category, limit=limit)]

    def page_home(self) -> bytes:
        s = self.settings
        status = self.status.games()
        online = self.data.online_players()
        per_game = {key: 0 for key in GAME_TITLES}
        for player in online:
            short = GAME_TO_SHORT.get(player.game)
            if short:
                per_game[short] += 1
        running = sum(1 for v in status.values() if v == "online")
        enabled = sum(1 for v in status.values() if v != "disabled")

        cards = []
        for game, (short_title, _) in GAME_TITLES.items():
            top = self.top_rows(game)
            rows = "".join(
                f'<tr><td>{i}</td><td><a href="/spieler/{quote(name)}">{e(name)}</a></td><td>{e(val)}</td></tr>'
                for i, (name, val) in enumerate(top, 1)
            ) or ""
            table = f'<table class="mini">{rows}</table>' if rows else '<div class="empty">Noch keine Rennen gefahren.</div>'
            dl = (f'<a class="btn p" href="/download/{game}"><span>Client laden</span></a>'
                  if self.packages.available(game) else '<a class="btn p dis"><span>Client fehlt</span></a>')
            cards.append(f"""<div class="card {game}">
<div class="top"><div><h3>{e(short_title)}</h3><div class="sub">{per_game[game]} Spieler online</div></div>{status_badge(status[game])}</div>
{table}
<div class="btns">{dl}<a class="btn" href="/rangliste/{game}"><span>Rangliste</span></a></div></div>""")

        online_html = "".join(
            f'<li><span><a href="/spieler/{quote(p.persona)}">{e(p.persona)}</a></span>'
            f'<span><span class="tag {GAME_TO_SHORT.get(p.game, "")}">{e(GAME_TITLES.get(GAME_TO_SHORT.get(p.game, ""), (p.game,))[0])}</span>'
            f' <span class="muted">{ago(p.since)}</span></span></li>'
            for p in online
        ) or '<li class="muted">Gerade ist niemand online.</li>'

        races = self.data.recent_races(limit=8)
        race_html = "".join(
            f'<li><span><span class="tag {GAME_TO_SHORT.get(r.game, "")}">{e(GAME_TITLES.get(GAME_TO_SHORT.get(r.game, ""), (r.game,))[0])}</span> '
            f'{e(r.track or "Rennen")} <span class="muted">· {r.players} Fahrer</span></span>'
            f'<span>🏆 {e(r.winner)} <span class="muted">{ago(r.finished_at)}</span></span></li>'
            for r in races
        ) or '<li class="muted">Noch keine Rennen aufgezeichnet.</li>'

        register_btn = ('<a class="btn p" href="/registrieren" style="--c:var(--acc)"><span>Account erstellen</span></a>'
                        if s.registration else "")
        body = f"""
<section class="hero"><div>
<h1>Underground 2 · Most Wanted · Carbon</h1>
<p>Unser eigener Online-Server für die drei Klassiker. Account anlegen, Client laden, losfahren.</p>
<div style="margin-top:18px;display:flex;gap:12px;flex-wrap:wrap;align-items:center">{register_btn}
<span class="chip">Server&nbsp;<b>{e(s.public_host)}</b></span></div></div>
<div class="kpis"><div class="kpi"><b>{len(online)}</b><small>online</small></div>
<div class="kpi"><b>{self.data.account_count()}</b><small>Accounts</small></div>
<div class="kpi"><b>{running}/{enabled}</b><small>Spiele aktiv</small></div></div></section>
<section class="games">{''.join(cards)}</section>
{self._news_panel()}
<h2>So kommst du online</h2>
<section class="steps">
<div class="step"><b>1</b><h3>Account</h3><p>{'<a href="/registrieren">Account erstellen</a> – ' if s.registration else ''}ein Account gilt für alle drei Spiele.</p></div>
<div class="step"><b>2</b><h3>Client</h3><p>ZIP für dein Spiel laden und den Inhalt <b>direkt neben die Spiel-exe</b> kopieren. Ist alles fertig eingestellt.</p></div>
<div class="step"><b>3</b><h3>Losfahren</h3><p>Spiel starten, Online-Modus wählen und mit deinem Account einloggen.</p></div>
</section>
<section class="cols"><div class="panel"><h2>Jetzt online</h2><ul class="list">{online_html}</ul></div>
<div class="panel"><h2>Letzte Rennen</h2><ul class="list">{race_html}</ul></div></section>"""
        return layout(s, "Dashboard", body, "home")

    def page_downloads(self) -> bytes:
        cards = []
        for game, package in PACKAGES.items():
            ok = self.packages.available(game)
            btn = (f'<a class="btn p" href="/download/{game}"><span>ZIP herunterladen</span></a>'
                   if ok else '<a class="btn p dis"><span>Nicht verfügbar</span></a>')
            cards.append(f"""<div class="card {game}"><div><h3>{e(GAME_TITLES[game][0])}</h3>
<div class="sub">Enthält <code>dinput8.dll</code>, <code>{e(package.asi)}</code>, <code>{e(package.ini)}</code></div></div>
<p class="muted" style="margin:0">Alles direkt neben die <code>{e(package.exe)}</code> kopieren.</p>
<div class="btns">{btn}</div></div>""")
        body = f"""<div class="page"><h1>Downloads</h1>
<p class="muted">Die Pakete sind fertig auf diesen Server (<code>{e(self.settings.public_host)}</code>) eingestellt.</p>
<section class="games" style="margin-top:22px">{''.join(cards)}</section>
<div class="panel"><h2>Wenn „Cannot connect to EA Nation“ kommt</h2>
<ul class="list">
<li><span>Nach dem Start muss neben der exe eine <code>net_….log</code> entstehen. Fehlt sie, lädt das Plugin nicht.</span></li>
<li><span>Nur die <code>dinput8.dll</code> aus dem Paket verwenden – die 64-Bit-Version funktioniert nicht.</span></li>
<li><span>Carbon braucht die PC-Version 1.4 der <code>NFSC.exe</code>.</span></li>
<li><span>Liegt das Spiel unter <code>C:\\Programme (x86)</code>, einmal als Administrator starten.</span></li>
</ul></div></div>"""
        return layout(self.settings, "Downloads", body, "downloads")

    def page_register(self, *, error: str = "", done: str = "", values: dict[str, str] | None = None) -> bytes:
        s = self.settings
        v = values or {}
        if not s.registration:
            body = '<div class="page"><h1>Registrierung</h1><div class="msg err">Die Registrierung ist derzeit deaktiviert.</div></div>'
            return layout(s, "Registrierung", body, "register")
        if done:
            downloads = " ".join(
                f'<a class="btn p" style="--c:var(--{g})" href="/download/{g}"><span>{e(GAME_TITLES[g][0])}</span></a>'
                for g in PACKAGES if self.packages.available(g)
            )
            body = f"""<div class="page"><h1>Willkommen, {e(done)}!</h1>
<div class="msg ok">Dein Account ist angelegt. Er funktioniert in Underground 2, Most Wanted und Carbon.</div>
<p>Login im Spiel: Name <code>{e(done)}</code> und dein Passwort.</p>
<h2 style="margin-top:28px">Client herunterladen</h2><div class="btns">{downloads}</div></div>"""
            return layout(s, "Willkommen", body, "register")
        invite = ""
        if s.invite_code:
            invite = """<label for="code">Einladungscode</label>
<input id="code" name="code" required autocomplete="off">
<div class="hint">Bekommst du vom Server-Admin.</div>"""
        err = f'<div class="msg err">{e(error)}</div>' if error else ""
        body = f"""<div class="page"><h1>Account erstellen</h1>
<p class="muted">Ein Account für alle drei Spiele.</p>{err}
<form class="form" method="post" action="/registrieren" autocomplete="off">
<input type="hidden" name="csrf" value="{e(self.csrf_token())}">
<label for="name">Name</label>
<input id="name" name="name" required minlength="3" maxlength="15" pattern="[A-Za-z0-9_\\-]{{3,15}}" value="{e(v.get('name', ''))}">
<div class="hint">3–15 Zeichen: Buchstaben, Zahlen, <code>_</code> und <code>-</code>. So heißt du auch im Spiel.</div>
<label for="password">Passwort</label>
<input id="password" name="password" type="password" required minlength="4" maxlength="15">
<div class="hint">4–15 Zeichen, keine Leerzeichen und keine Umlaute (die Spiele können sie nicht eingeben).</div>
<label for="password2">Passwort wiederholen</label>
<input id="password2" name="password2" type="password" required minlength="4" maxlength="15">
<label for="email">E-Mail <span class="muted">(optional)</span></label>
<input id="email" name="email" type="email" maxlength="254" value="{e(v.get('email', ''))}">
{invite}
<div class="btns" style="margin-top:22px"><button class="btn p" style="--c:var(--acc)" type="submit"><span>Account erstellen</span></button></div>
</form></div>"""
        return layout(s, "Account erstellen", body, "register")

    def handle_register(self, fields: dict[str, str], client_ip: str) -> bytes:
        s = self.settings
        if not s.registration:
            return self.page_register()
        name = fields.get("name", "").strip()
        password = fields.get("password", "")
        password2 = fields.get("password2", "")
        email = fields.get("email", "").strip()
        values = {"name": name, "email": email}
        if not self.csrf_ok(fields.get("csrf", "")):
            return self.page_register(error="Das Formular ist abgelaufen. Bitte noch einmal absenden.", values=values)
        if s.invite_code and not hmac.compare_digest(fields.get("code", "").strip(), s.invite_code):
            return self.page_register(error="Der Einladungscode stimmt nicht.", values=values)
        if not NAME_RE.fullmatch(name):
            return self.page_register(error="Der Name muss 3–15 Zeichen lang sein (A–Z, 0–9, _ und -).", values=values)
        if not PASSWORD_RE.fullmatch(password):
            return self.page_register(error="Das Passwort muss 4–15 Zeichen lang sein, ohne Leerzeichen und Umlaute.", values=values)
        if password != password2:
            return self.page_register(error="Die Passwörter stimmen nicht überein.", values=values)
        if email and not EMAIL_RE.fullmatch(email):
            return self.page_register(error="Die E-Mail-Adresse sieht ungültig aus.", values=values)
        if not self.register_limit.allow(client_ip):
            return self.page_register(error="Zu viele Registrierungen von dieser Adresse. Bitte später erneut versuchen.", values=values)
        try:
            self.registrar.create(name, password, email)
        except ValueError as exc:
            return self.page_register(error=str(exc), values=values)
        except Exception:  # pragma: no cover - unexpected database failure
            log.exception("registration failed for %s", name)
            return self.page_register(error="Interner Fehler beim Anlegen. Bitte dem Admin Bescheid geben.", values=values)
        log.info("account registered via portal: %s from %s", name, client_ip)
        return self.page_register(done=name)

    def page_board(self, game: str, category: int | None) -> bytes:
        title = GAME_TITLES[game][1]
        status = self.status.games()[game]
        if game == "carbon":
            rows = self.data.carbon_leaderboard()
            body_rows = "".join(
                f'<tr class="g{r.position}"><td class="pos">{r.position}</td>'
                f'<td><a href="/spieler/{quote(r.persona)}">{e(r.persona)}</a></td>'
                f'<td class="n">{fmt_int(r.skill)}</td><td class="n">{fmt_int(r.rep)}</td>'
                f'<td class="n hide">{r.started}</td><td class="n hide">{r.finished}</td>'
                f'<td class="n hide">{r.dnf}</td><td class="n">{r.finish_rate:.0f}%</td></tr>'
                for r in rows
            )
            head = ('<tr><th>#</th><th>Fahrer</th><th class="n">Skill</th><th class="n">REP</th>'
                    '<th class="n hide">Gestartet</th><th class="n hide">Beendet</th><th class="n hide">DNF</th>'
                    '<th class="n">Beendet %</th></tr>')
            tabs = ""
        else:
            categories = U2_CATEGORIES if game == "u2" else MW_CATEGORIES
            valid = [c for c, _ in categories]
            category = category if category in valid else valid[0]
            rows = self.data.classic_leaderboard(SHORT_TO_GAME[game], category)
            body_rows = "".join(
                f'<tr class="g{r.position}"><td class="pos">{r.position}</td>'
                f'<td><a href="/spieler/{quote(r.persona)}">{e(r.persona)}</a></td>'
                f'<td class="n">{fmt_int(r.rep)}</td><td class="n">{r.wins}</td><td class="n">{r.losses}</td>'
                f'<td class="n hide">{r.disconnects}</td><td class="n">{r.win_rate:.0f}%</td></tr>'
                for r in rows
            )
            head = ('<tr><th>#</th><th>Fahrer</th><th class="n">REP</th><th class="n">Siege</th>'
                    '<th class="n">Niederl.</th><th class="n hide">Abbrüche</th><th class="n">Siegquote</th></tr>')
            tabs = '<div class="tabs">' + "".join(
                f'<a class="{"on" if c == category else ""}" href="/rangliste/{game}?k={c}">{e(label)}</a>'
                for c, label in categories
            ) + "</div>"
        table = (f'<div class="panel" style="padding:6px 8px"><table class="board"><thead>{head}</thead><tbody>{body_rows}</tbody></table></div>'
                 if body_rows else '<div class="panel empty">In dieser Wertung ist noch niemand gefahren.</div>')
        dl = (f'<a class="btn p" href="/download/{game}"><span>Client laden</span></a>'
              if self.packages.available(game) else "")
        body = f"""<div class="page {game}">
<div style="display:flex;justify-content:space-between;align-items:end;gap:16px;flex-wrap:wrap">
<div><h1>{e(title)}</h1><div style="margin-top:8px">{status_badge(status)}</div></div><div class="btns">{dl}</div></div>
<h2 style="margin-top:28px">Rangliste</h2>{tabs}{table}</div>"""
        return layout(self.settings, f"Rangliste {title}", body, game)

    def page_player(self, name: str) -> bytes | None:
        display = self.data.persona_exists(name)
        if not display:
            return None
        online = {p.persona.casefold(): p for p in self.data.online_players()}
        now_playing = online.get(display.casefold())
        sections = []
        for game, categories in (("u2", U2_CATEGORIES), ("mw", MW_CATEGORIES)):
            rows = []
            for category, label in categories:
                found = self.data.classic_leaderboard(SHORT_TO_GAME[game], category, persona=display)
                if found:
                    r = found[0]
                    rows.append(f'<tr><td>{e(label)}</td><td class="n">#{r.position}</td><td class="n">{fmt_int(r.rep)}</td>'
                                f'<td class="n">{r.wins}&thinsp;/&thinsp;{r.losses}</td></tr>')
            content = (f'<table class="board"><thead><tr><th>Wertung</th><th class="n">Platz</th><th class="n">REP</th>'
                       f'<th class="n">S&thinsp;/&thinsp;N</th></tr></thead><tbody>{"".join(rows)}</tbody></table>'
                       if rows else '<div class="empty">Noch keine Rennen.</div>')
            sections.append(f'<div class="card {game}"><h3>{e(GAME_TITLES[game][0])}</h3>{content}</div>')
        carbon = [r for r in self.data.carbon_leaderboard(limit=100000) if r.persona.casefold() == display.casefold()]
        if carbon:
            r = carbon[0]
            content = (f'<table class="board"><tbody><tr><td>Platz</td><td class="n">#{r.position}</td></tr>'
                       f'<tr><td>Skill</td><td class="n">{fmt_int(r.skill)}</td></tr><tr><td>REP</td><td class="n">{fmt_int(r.rep)}</td></tr>'
                       f'<tr><td>Rennen gestartet</td><td class="n">{r.started}</td></tr><tr><td>Beendet</td><td class="n">{r.finished}</td></tr>'
                       f'<tr><td>DNF</td><td class="n">{r.dnf}</td></tr></tbody></table>')
        else:
            content = '<div class="empty">Noch keine Rennen.</div>'
        sections.append(f'<div class="card carbon"><h3>Carbon</h3>{content}</div>')
        playing = ""
        if now_playing:
            short = GAME_TO_SHORT.get(now_playing.game, "")
            playing = (f'<span class="st online"><i></i>Online in {e(GAME_TITLES.get(short, (now_playing.game,))[0])}</span>')
        body = f"""<div class="page"><h1>{e(display)}</h1><div style="margin-top:8px">{playing}</div>
<section class="games" style="margin-top:24px;align-items:start">{''.join(sections)}</section></div>"""
        return layout(self.settings, display, body)

    def api_status(self) -> bytes:
        online = self.data.online_players()
        payload = {
            "host": self.settings.public_host,
            "games": self.status.games(),
            "online": [{"persona": p.persona, "game": GAME_TO_SHORT.get(p.game, p.game), "since": int(p.since)} for p in online],
            "accounts": self.data.account_count(),
        }
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    # ---- news ------------------------------------------------------------ #
    def _news_panel(self, heading: bool = True) -> str:
        entries = self.news.all()
        custom = [entry for entry in entries.values() if entry.custom]
        if not custom:
            return ""
        if len(custom) == 2 and custom[0].text == custom[1].text:
            boxes = [("Underground 2 · Most Wanted", custom[0])]
        else:
            boxes = [(GAME_TITLES[entry.game][0], entry) for entry in custom]
        html_boxes = "".join(
            f'<div class="newsbox"><div class="bar">NEWS · {e(title.upper())}</div>'
            f'<div class="txt">{e(entry.text)}</div></div>'
            for title, entry in boxes
        )
        columns = "1fr 1fr" if len(boxes) > 1 else "1fr"
        title = '<h2>News</h2>' if heading else ''
        return (f'{title}<section class="newsgrid" style="grid-template-columns:{columns}">'
                f'{html_boxes}</section>')

    # ---- admin --------------------------------------------------------------- #
    def page_admin_login(self, *, error: str = "") -> bytes:
        if not self.admin.configured():
            body = """<div class="page"><h1>Admin</h1>
<div class="msg err">Es ist noch kein Portal-Admin eingerichtet.</div>
<p>Auf dem Server einen bestehenden Spiel-Account zum Admin machen:</p>
<p><code>docker exec nfs-online nfs portal-admin add DEINNAME</code></p>
<p class="muted">Danach hier mit dem Spiel-Account und dessen Passwort anmelden.</p></div>"""
            return layout(self.settings, "Admin", body)
        err = f'<div class="msg err">{e(error)}</div>' if error else ""
        body = f"""<div class="page"><h1>Admin-Login</h1>
<p class="muted">Mit deinem Spiel-Account anmelden.</p>{err}
<form class="form" method="post" action="/admin/login">
<label for="name">Name</label><input id="name" name="name" required autocomplete="username">
<label for="password">Passwort</label><input id="password" name="password" type="password" required autocomplete="current-password">
<div class="btns" style="margin-top:22px"><button class="btn p" style="--c:var(--acc)" type="submit"><span>Anmelden</span></button></div>
</form></div>"""
        return layout(self.settings, "Admin", body)

    def admin_header(self, user: str, active: str, message: str = "", error: str = "") -> str:
        token = self.admin.csrf(user)
        tabs = "".join(
            f'<a class="{"on" if key == active else ""}" href="{href}">{label}</a>'
            for key, href, label in (("news", "/admin", "News"), ("players", "/admin/spieler", "Spieler"),
                                     ("diagnose", "/admin/diagnose", "Diagnose"),
                                     ("server", "/admin/server", "Server"))
        )
        ok = f'<div class="msg ok">{e(message)}</div>' if message else ""
        err = f'<div class="msg err">{e(error)}</div>' if error else ""
        return f"""<div class="adminbar"><h1>Admin</h1>
<form method="post" action="/admin/logout"><input type="hidden" name="csrf" value="{token}">
<span class="muted">Angemeldet als <b>{e(user)}</b></span>&nbsp;
<button class="btn" type="submit"><span>Abmelden</span></button></form></div>
<div class="tabs" style="--c:var(--acc);margin-top:14px">{tabs}</div>{ok}{err}"""

    def page_admin(self, user: str, *, message: str = "") -> bytes:
        entries = self.news.all()
        same = entries["u2"].custom and entries["u2"].text == entries["mw"].text
        token = self.admin.csrf(user)

        def editor(game: str, label: str) -> str:
            entry = entries[game]
            value = entry.text if entry.custom else ""
            info = (f'Zuletzt geändert {ago(entry.updated)} von {e(entry.author or "?")}'
                    if entry.custom else "Standardtext aktiv (Feld leer lassen = Standard)")
            return f"""<div class="panel" id="box-{game}"><h3 style="margin-bottom:10px">{e(label)}</h3>
<textarea name="{game}" maxlength="2000" placeholder="{e(entries[game].text if not entry.custom else '')}">{e(value)}</textarea>
<div class="hint muted" style="font-size:13px;margin-top:6px">{info}</div></div>"""

        body = f"""<div class="page">{self.admin_header(user, "news", message)}
<h2 style="margin-top:26px">In-Game-News</h2>
<p class="muted">Erscheint in Underground 2 und Most Wanted im Online-Menü unter „News“ – sofort, ohne Neustart.
Carbon hat keine News-Seite. Umlaute funktionieren, Emojis werden im Spiel zu „?“. Reiner Text, Zeilenumbrüche bleiben erhalten.</p>
<form method="post" action="/admin/news" class="form" style="max-width:none">
<input type="hidden" name="csrf" value="{token}">
<label style="display:flex;gap:10px;align-items:center;font-weight:600">
<input type="checkbox" name="same" value="1" style="width:auto" {"checked" if same else ""}
>
Gleiche News für beide Spiele (der U2-Text gilt auch für Most Wanted)</label>
<section class="newsgrid" style="margin-top:14px">{editor("u2", "Underground 2")}{editor("mw", "Most Wanted")}</section>
<div class="btns"><button class="btn p" style="--c:var(--acc)" type="submit"><span>News speichern</span></button></div>
</form>
<h2 style="margin-top:34px">Vorschau</h2>{self._news_panel(heading=False) or '<p class="muted">Aktuell laufen die Standardtexte.</p>'}
</div>"""
        return layout(self.settings, "Admin", body)

    def save_news(self, user: str, fields: dict[str, str]) -> str:
        u2 = fields.get("u2", "")
        mw = u2 if fields.get("same") == "1" else fields.get("mw", "")
        self.news.set("u2", u2, author=user)
        self.news.set("mw", mw, author=user)
        log.info("in-game news updated by %s", user)
        return "News gespeichert – sie sind ab sofort im Spiel zu sehen."

    # ---- admin: players ---------------------------------------------------- #
    def page_admin_players(self, user: str, *, message: str = "", error: str = "") -> bytes:
        token = self.admin.csrf(user)

        def action(name: str, act: str, label: str, style: str = "") -> str:
            return (f'<form method="post" action="/admin/spieler" style="display:inline">'
                    f'<input type="hidden" name="csrf" value="{token}"><input type="hidden" name="name" value="{e(name)}">'
                    f'<input type="hidden" name="action" value="{act}">'
                    f'<button class="mini-btn {style}" type="submit">{label}</button></form>')

        rows = []
        for row in self.players.rows():
            if row.banned:
                status = '<span class="tag" style="background:var(--bad)">Gesperrt</span>'
            elif not row.enabled:
                status = '<span class="tag" style="background:var(--mute)">Deaktiviert</span>'
            else:
                status = '<span class="muted">aktiv</span>'
            short = GAME_TO_SHORT.get(row.online_game, "")
            online = (f'<span class="tag {short}">{e(GAME_TITLES.get(short, (row.online_game,))[0])}</span>'
                      if row.online_game else '<span class="muted">–</span>')
            buttons = []
            if row.online_game:
                buttons.append(action(row.name, "kick", "Kicken"))
            buttons.append(action(row.name, "unban", "Entsperren") if row.banned else action(row.name, "ban", "Sperren", "bad"))
            buttons.append(action(row.name, "enable", "Aktivieren") if not row.enabled else action(row.name, "disable", "Deaktivieren"))
            buttons.append(action(row.name, "admin-off", "Admin entziehen") if row.admin else action(row.name, "admin-on", "Zum Admin"))
            password = (f'<form method="post" action="/admin/spieler" style="display:inline-flex;gap:6px">'
                        f'<input type="hidden" name="csrf" value="{token}"><input type="hidden" name="name" value="{e(row.name)}">'
                        f'<input type="hidden" name="action" value="password">'
                        f'<input class="mini-in" name="value" placeholder="neues Passwort" minlength="4" maxlength="15" required autocomplete="off">'
                        f'<button class="mini-btn" type="submit">Setzen</button></form>')
            badge = ' <span class="tag" style="background:var(--acc)">Admin</span>' if row.admin else ""
            rows.append(f'<tr><td><a href="/spieler/{quote(row.personas[0] if row.personas else row.name)}">{e(row.name)}</a>{badge}'
                        f'<div class="muted" style="font-size:12px">{e(row.email)}</div></td>'
                        f'<td>{status}</td><td>{online}</td><td class="acts">{"".join(buttons)}</td><td>{password}</td></tr>')
        table = ('<div class="panel" style="padding:6px 8px;overflow-x:auto"><table class="board"><thead><tr><th>Account</th><th>Status</th>'
                 '<th>Online</th><th>Aktionen</th><th>Passwort</th></tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>'
                 if rows else '<div class="panel empty">Noch keine Accounts.</div>')
        body = f"""<div class="page">{self.admin_header(user, "players", message, error)}
<h2 style="margin-top:26px">Spieler ({len(rows)})</h2>
<p class="muted">Kicken trennt sofort, der Spieler kann sich wieder einloggen. Sperren trennt und verhindert neue Logins.
Ein neues Passwort sagst du dem Spieler direkt – es wird nirgends angezeigt oder verschickt.</p>{table}</div>"""
        return layout(self.settings, "Spieler", body)

    def handle_players(self, user: str, fields: dict[str, str]) -> bytes:
        try:
            message = self.players.apply(user, fields.get("action", ""), fields.get("name", ""), fields.get("value", ""))
            log.info("admin %s: %s %s", user, fields.get("action"), fields.get("name"))
            return self.page_admin_players(user, message=message)
        except ValueError as exc:
            return self.page_admin_players(user, error=str(exc))

    # ---- admin: diagnose ------------------------------------------------------ #
    def page_admin_diagnose(self, user: str, *, message: str = "", error: str = "") -> bytes:
        token = self.admin.csrf(user)
        session = self.diagnose.session()
        url = f"http://{self.settings.public_host}:{self.settings.listen_port}/diagnose"
        if session is None:
            state = f"""<div class="panel"><h3>Keine Session aktiv</h3>
<p class="muted">Starte eine Session direkt bevor ihr spielt. Ab dann merkt sich der Server, welche Log-Zeilen dazugehören.
Spieler können während der Session ihre Client-Logs unter <code>{e(url)}</code> hochladen.</p>
<form method="post" action="/admin/diagnose"><input type="hidden" name="csrf" value="{token}">
<input type="hidden" name="action" value="start">
<div class="btns"><button class="btn p" style="--c:var(--ok)" type="submit"><span>Diagnose-Session starten</span></button></div></form></div>"""
        else:
            uploads = "".join(
                f'<li><span>{e(item["player"])} · <code>{e(item["file"])}</code></span>'
                f'<span class="muted">{item["size"] // 1024} KB · {ago(item["at"])}</span></li>'
                for item in session.uploads
            ) or '<li class="muted">Noch keine Client-Logs hochgeladen.</li>'
            state = f"""<div class="panel"><div class="adminbar"><h3><span class="st online"><i></i></span> Session läuft seit {ago(session.started)}</h3>
<span class="muted">gestartet von {e(session.started_by)}</span></div>
<p class="muted">Upload-Seite für Spieler: <a href="/diagnose"><code>{e(url)}</code></a></p>
<h3 style="margin:16px 0 6px">Client-Logs</h3><ul class="list">{uploads}</ul>
<form method="post" action="/admin/diagnose" class="form" style="max-width:none;margin-top:16px">
<input type="hidden" name="csrf" value="{token}"><input type="hidden" name="action" value="finish">
<label for="notes">Was ist passiert?</label>
<textarea id="notes" name="notes" maxlength="20000" placeholder="z.B. 21:40 zweites Rennen in U2 mit Kevin und Dominik: nach dem Laden Verbindungsabbruch bei Kevin ..."></textarea>
<div class="btns" style="margin-top:12px"><button class="btn p" style="--c:var(--acc)" type="submit"><span>Beenden &amp; Paket erstellen</span></button></div></form>
<form method="post" action="/admin/diagnose" style="margin-top:10px"><input type="hidden" name="csrf" value="{token}">
<input type="hidden" name="action" value="cancel"><button class="mini-btn bad" type="submit">Session verwerfen</button></form></div>"""
        packages = "".join(
            f'<li><span><a href="/admin/diagnose/download/{e(p.path.name)}">{e(p.path.name)}</a></span>'
            f'<span class="muted">{p.size // 1024} KB · {ago(p.created)} '
            f'<form method="post" action="/admin/diagnose" style="display:inline"><input type="hidden" name="csrf" value="{token}">'
            f'<input type="hidden" name="action" value="delete"><input type="hidden" name="name" value="{e(p.path.name)}">'
            f'<button class="mini-btn bad" type="submit">Löschen</button></form></span></li>'
            for p in self.diagnose.packages()
        ) or '<li class="muted">Noch keine Pakete.</li>'
        body = f"""<div class="page">{self.admin_header(user, "diagnose", message, error)}
<h2 style="margin-top:26px">Diagnose</h2>
<p class="muted">Für die Fehlersuche bei Lobby-, Verbindungs- und Rennproblemen. Das Paket enthält die Server-Logs
der Session, die aufgezeichneten Rennen, die Config (ohne Geheimnisse), die hochgeladenen Client-Logs und deine Notizen –
keine Passwörter und keine Datenbank.</p>
<section class="cols" style="margin-top:16px">{state}
<div class="panel"><h3>So geht's</h3><ol class="muted" style="padding-left:18px;margin:8px 0 0">
<li>Session starten.</li>
<li>Mitspieler setzen in ihrer <code>net_*.ini</code> unter <code>[logging]</code> <code>udp_trace = true</code> (nur für die Session).</li>
<li>Spielen, bis der Fehler auftritt – Uhrzeit notieren.</li>
<li>Mitspieler laden ihre <code>net_u2.log</code> / <code>net_mw.log</code> / <code>net_carbon.log</code> aus dem Spielordner hoch.</li>
<li>Session beenden, Paket herunterladen und zur Auswertung weitergeben.</li>
<li>Danach <code>udp_trace</code> wieder auf <code>false</code> stellen.</li></ol></div></section>
<h2>Pakete</h2><div class="panel"><ul class="list">{packages}</ul></div></div>"""
        return layout(self.settings, "Diagnose", body)

    def handle_diagnose(self, user: str, fields: dict[str, str]) -> bytes:
        action = fields.get("action", "")
        try:
            if action == "start":
                self.diagnose.start(user)
                log.info("diagnose session started by %s", user)
                return self.page_admin_diagnose(user, message="Session gestartet – jetzt spielen.")
            if action == "cancel":
                self.diagnose.cancel()
                return self.page_admin_diagnose(user, message="Session verworfen.")
            if action == "finish":
                package = self.diagnose.finish(user, fields.get("notes", ""), {"check.txt": self._check_report()})
                log.info("diagnose package %s created by %s", package.path.name, user)
                return self.page_admin_diagnose(user, message=f"Paket {package.path.name} erstellt – unten herunterladen.")
            if action == "delete":
                self.diagnose.delete(fields.get("name", ""))
                return self.page_admin_diagnose(user, message="Paket gelöscht.")
        except ValueError as exc:
            return self.page_admin_diagnose(user, error=str(exc))
        return self.page_admin_diagnose(user, error="Unbekannte Aktion.")

    def _check_report(self) -> str:
        try:
            from common.config import read_configuration_file
            from common.config_lint import lint_configuration

            findings = lint_configuration(read_configuration_file(self.settings.app_root / "config" / "server.toml"))
            lines = [item.render() for item in findings] or ["no findings"]
        except Exception as exc:  # pragma: no cover - report, never fail the package
            lines = [f"check failed: {exc}"]
        status = self.status.games()
        lines.append("services: " + ", ".join(f"{game}={state}" for game, state in status.items()))
        return "\n".join(lines) + "\n"

    def page_upload(self, *, message: str = "", error: str = "") -> bytes:
        session = self.diagnose.session()
        if session is None:
            body = '<div class="page"><h1>Log hochladen</h1><div class="msg err">Gerade läuft keine Diagnose-Session.</div></div>'
            return layout(self.settings, "Log hochladen", body)
        ok = f'<div class="msg ok">{e(message)}</div>' if message else ""
        err = f'<div class="msg err">{e(error)}</div>' if error else ""
        body = f"""<div class="page"><h1>Log hochladen</h1>
<p class="muted">Hilf bei der Fehlersuche: lade die Log-Datei des Online-Plugins aus deinem Spielordner hoch
(<code>net_u2.log</code>, <code>net_mw.log</code> oder <code>net_carbon.log</code>, neben der Spiel-exe).</p>{ok}{err}
<form class="form" method="post" action="/diagnose" enctype="multipart/form-data">
<label for="player">Dein Name</label><input id="player" name="player" required maxlength="20">
<label for="file">Log-Datei</label><input id="file" name="file" type="file" required accept=".log,.txt">
<div class="hint">Max. 8 MB. Liegt das Spiel unter C:\\Programme (x86), findest du die Datei evtl. unter
%LOCALAPPDATA%\\VirtualStore\\Program Files (x86)\\…</div>
<div class="btns" style="margin-top:22px"><button class="btn p" style="--c:var(--acc)" type="submit"><span>Hochladen</span></button></div>
</form></div>"""
        return layout(self.settings, "Log hochladen", body)

    def handle_upload(self, content_type: str, body: bytes, client_ip: str) -> bytes:
        if not self.upload_limit.allow(client_ip):
            return self.page_upload(error="Zu viele Uploads – bitte später erneut.")
        try:
            fields = parse_multipart(content_type, body)
            player = fields.get("player", ("", b""))[1].decode("utf-8", errors="replace")
            filename, data = fields.get("file", ("", b""))
            stored = self.diagnose.add_upload(player, filename, data)
        except ValueError as exc:
            return self.page_upload(error=str(exc))
        log.info("client log uploaded: %s from %s", stored, client_ip)
        return self.page_upload(message="Danke! Die Datei ist angekommen.")

    # ---- setup wizard / server settings ------------------------------------- #
    def setup_needed(self) -> bool:
        return not portal_setup.setup_completed(self.settings.app_root, load_admins(self.settings.app_root / "data"))

    def setup_cookie_ok(self, cookie_header: str | None) -> bool:
        expected = hmac.new(self.admin.secret, b"setup|" + portal_setup.setup_token(self.settings.app_root).encode(),
                            hashlib.sha256).hexdigest()[:40]
        for part in (cookie_header or "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == "nfs_setup" and hmac.compare_digest(value, expected):
                return True
        return False

    def setup_cookie(self) -> str:
        value = hmac.new(self.admin.secret, b"setup|" + portal_setup.setup_token(self.settings.app_root).encode(),
                         hashlib.sha256).hexdigest()[:40]
        return f"nfs_setup={value}; Path=/; Max-Age=3600; HttpOnly; SameSite=Strict"

    def _server_fields(self, request_host: str | None, values: dict[str, object]) -> str:
        current = str(values.get("host") or self.settings.public_host)
        suggestions = portal_setup.host_suggestions(request_host)
        if current in {"127.0.0.1", "localhost"} and suggestions:
            current = suggestions[0][0]  # loopback is never what players need
        options = "".join(
            f'<label class="choice"><input type="radio" name="host_choice" value="{e(addr)}" {"checked" if addr == current else ""}>'
            f'<span><b>{e(addr)}</b> <span class="muted">– {e(label)}</span></span></label>'
            for addr, label in suggestions
        )
        custom_checked = "checked" if current not in [a for a, _ in suggestions] else ""
        games = values.get("games") or self.settings.default_games
        game_boxes = "".join(
            f'<label class="choice"><input type="checkbox" name="game_{g}" value="1" {"checked" if g in games else ""}>'
            f'<span><b>{e(GAME_TITLES[g][1])}</b></span></label>'
            for g in ("u2", "mw", "carbon")
        )
        mode = str(values.get("registration") or self.settings.registration_mode)
        invite = str(values.get("invite_code") or self.settings.invite_code)
        title = str(values.get("title") or self.settings.title)

        def radio(value: str, label: str, hint: str) -> str:
            return (f'<label class="choice"><input type="radio" name="registration" value="{value}" {"checked" if mode == value else ""}>'
                    f'<span><b>{label}</b> <span class="muted">– {hint}</span></span></label>')

        return f"""<div class="panel"><h3>Server-Adresse</h3>
<p class="muted">Diese Adresse tragen die Client-Pakete ein. Im Heimnetz/auf der LAN-Party die LAN-IP des Servers,
für Spiele über das Internet einen DNS-Namen (z. B. <code>nfs.deine-domain.at</code>) mit Portfreigaben im Router.</p>
{options}
<label class="choice"><input type="radio" name="host_choice" value="custom" {custom_checked}>
<span><b>Andere Adresse:</b></span></label>
<input name="host_custom" value="{e(current if custom_checked else '')}" placeholder="z. B. 192.168.1.50 oder nfs.example.com" style="margin-top:4px"></div>
<div class="panel"><h3>Spiele</h3><p class="muted">Nur aktivierte Spiele belegen Ports und erscheinen im Portal als online.</p>{game_boxes}</div>
<div class="panel"><h3>Portal</h3>
<label for="title">Name der Seite</label><input id="title" name="title" maxlength="40" value="{e(title)}">
<label style="margin-top:16px">Registrierung</label>
{radio("open", "Offen", "jeder im Netz kann sich einen Account anlegen")}
{radio("code", "Mit Einladungscode", "nur wer den Code kennt")}
<input name="invite_code" value="{e(invite)}" maxlength="40" placeholder="Einladungscode" autocomplete="off" style="margin:4px 0 6px">
{radio("off", "Geschlossen", "Accounts legst nur du an (Admin → Spieler bzw. CLI)")}</div>"""

    def _parse_server_fields(self, fields: dict[str, str]) -> dict[str, object]:
        choice = fields.get("host_choice", "custom")
        host = fields.get("host_custom", "") if choice == "custom" else choice
        games = [g for g in ("u2", "mw", "carbon") if fields.get(f"game_{g}") == "1"]
        mode = fields.get("registration", "open")
        values: dict[str, object] = {
            "host": host.strip(), "games": games,
            "registration": mode if mode in portal_setup.REGISTRATION_MODES else "open",
            "invite_code": fields.get("invite_code", "").strip(),
            "title": fields.get("title", "").strip()[:40] or "NFS Online",
        }
        values["host"] = portal_setup.validate_host(str(values["host"]))
        if not games:
            raise ValueError("Mindestens ein Spiel aktivieren.")
        if values["registration"] == "code" and len(str(values["invite_code"])) < 4:
            raise ValueError("Der Einladungscode muss mindestens 4 Zeichen haben.")
        findings = portal_setup.lint(self.settings.app_root, str(values["host"]), games)
        errors = [item for item in findings if item.level == "error"]
        if errors:
            raise ValueError("Konfigurationsproblem: " + "; ".join(item.render() for item in errors))
        return values

    def _apply_server_values(self, values: dict[str, object], user: str) -> tuple[bool, str]:
        old_host, old_games = self.settings.public_host, tuple(self.settings.default_games)
        portal_setup.save(self.settings.app_root, {
            "public_host": values["host"], "games": values["games"], "title": values["title"],
            "registration": values["registration"],
            "invite_code": values["invite_code"] if values["registration"] == "code" else "",
            "updated_by": user, "updated": time.time(),
        })
        self.settings.apply_overrides(portal_setup.load(self.settings.app_root))
        self.packages.host = self.settings.public_host
        needs_restart = (str(values["host"]) != old_host or tuple(values["games"]) != old_games)
        if not needs_restart:
            return False, ""
        ok, output = portal_setup.apply_server_settings(self.settings.app_root, str(values["host"]), list(values["games"]))
        if not ok:
            raise ValueError("Übernehmen fehlgeschlagen: " + output[-400:])
        log.info("server settings changed by %s: host=%s games=%s", user, values["host"], values["games"])
        return portal_setup.request_restart(self.settings.app_root), output

    def page_restarting(self, title: str, text: str, target: str) -> bytes:
        body = f"""<div class="page"><h1>{e(title)}</h1><div class="msg ok">{e(text)}</div>
<p class="muted">Die Spiel-Dienste starten neu – das dauert etwa 20 Sekunden. Diese Seite lädt sich danach selbst neu.</p></div>"""
        page = layout(self.settings, title, body).decode("utf-8")
        page = page.replace("<head>", f'<head><meta http-equiv="refresh" content="25;url={e(target)}">', 1)
        return page.encode("utf-8")

    def page_setup_code(self, error: str = "") -> bytes:
        err = f'<div class="msg err">{e(error)}</div>' if error else ""
        body = f"""<div class="page"><h1>Einrichtung</h1>
<p class="muted">Willkommen! Dieser Server ist noch nicht eingerichtet. Zur Sicherheit brauchst du den Setup-Code
aus dem Server-Log:</p>
<p><code>docker logs nfs-online 2&gt;&amp;1 | grep Setup-Code</code></p>{err}
<form class="form" method="post" action="/setup/code">
<label for="code">Setup-Code</label><input id="code" name="code" required autocomplete="off" placeholder="XXXX-XXXX-XXXX">
<div class="btns" style="margin-top:22px"><button class="btn p" style="--c:var(--acc)" type="submit"><span>Weiter</span></button></div>
</form></div>"""
        return layout(self.settings, "Einrichtung", body)

    def page_setup(self, request_host: str | None, *, error: str = "", values: dict[str, object] | None = None) -> bytes:
        v = values or {}
        err = f'<div class="msg err">{e(error)}</div>' if error else ""
        body = f"""<div class="page"><h1>Einrichtung</h1>
<p class="muted">Vier Angaben, dann läuft dein Server. Alles lässt sich später im Admin-Bereich unter „Server“ ändern.</p>{err}
<form class="form setup" method="post" action="/setup" autocomplete="off" style="max-width:760px">
<section class="steps1">
{self._server_fields(request_host, v)}
<div class="panel"><h3>Dein Admin-Account</h3>
<p class="muted">Ein normaler Spiel-Account, mit dem du dich auch im Admin-Bereich anmeldest. Gibt es ihn schon, gib sein Passwort ein.</p>
<label for="admin_name">Name</label><input id="admin_name" name="admin_name" required minlength="3" maxlength="15" value="{e(v.get('admin_name', ''))}">
<label for="admin_password">Passwort</label><input id="admin_password" name="admin_password" type="password" required minlength="4" maxlength="15">
<label for="admin_password2">Passwort wiederholen</label><input id="admin_password2" name="admin_password2" type="password" required minlength="4" maxlength="15"></div>
</section>
<div class="btns" style="margin-top:22px"><button class="btn p" style="--c:var(--ok)" type="submit"><span>Server einrichten</span></button></div>
</form></div>"""
        return layout(self.settings, "Einrichtung", body)

    def handle_setup(self, fields: dict[str, str], request_host: str | None) -> tuple[bytes, str | None]:
        """Returns (page, admin cookie value or None)."""

        name = fields.get("admin_name", "").strip()
        password = fields.get("admin_password", "")
        keep = {"admin_name": name}
        try:
            values = self._parse_server_fields(fields)
            keep.update(values)
            if not NAME_RE.fullmatch(name):
                raise ValueError("Admin-Name: 3–15 Zeichen (A–Z, 0–9, _ und -).")
            if password != fields.get("admin_password2", ""):
                raise ValueError("Die Passwörter stimmen nicht überein.")
            database = self.registrar._database()
            if database.resolve_account(name) is None:
                if not PASSWORD_RE.fullmatch(password):
                    raise ValueError("Passwort: 4–15 Zeichen, keine Leerzeichen/Umlaute.")
                self.registrar.create(name, password, "")
            elif not database.authenticate(name, password).accepted:
                raise ValueError(f"Den Account {name} gibt es schon – das Passwort stimmt nicht.")
            canonical = database.resolve_account(name).account_name
            save_admins(self.settings.app_root / "data", [canonical])
            cookie, _ = self.admin.login(name, password)
            restarting, _ = self._apply_server_values(values, canonical)
            portal_setup.save(self.settings.app_root, {"setup_completed": time.time()})
            portal_setup.clear_setup_token(self.settings.app_root)
        except ValueError as exc:
            return self.page_setup(request_host, error=str(exc), values=keep), None
        log.info("setup completed by %s (host %s)", name, values["host"])
        if restarting:
            return self.page_restarting("Fertig!", f"Der Server ist eingerichtet. Spieler verbinden sich mit {values['host']}.",
                                        "/admin/server"), cookie
        text = "Der Server ist eingerichtet." + ("" if portal_setup.supervised() else
                                                 " Bitte die Dienste neu starten: nfs_online.py stop && nfs_online.py start")
        body = f'<div class="page"><h1>Fertig!</h1><div class="msg ok">{e(text)}</div><p><a href="/admin/server">Zum Admin-Bereich</a></p></div>'
        return layout(self.settings, "Fertig", body), cookie

    def page_admin_server(self, user: str, request_host: str | None, *, message: str = "", error: str = "",
                          values: dict[str, object] | None = None) -> bytes:
        token = self.admin.csrf(user)
        status = self.status.games()
        try:
            findings = portal_setup.lint(self.settings.app_root, self.settings.public_host,
                                         [g for g in self.settings.default_games])
        except Exception as exc:  # pragma: no cover
            findings = []
            error = error or f"Prüfung fehlgeschlagen: {exc}"
        check = "".join(
            f'<li><span class="{"st offline" if item.level == "error" else "muted"}">{e(item.render())}</span></li>'
            for item in findings
        ) or '<li><span class="st online"><i></i>Keine Probleme gefunden</span></li>'
        services = " ".join(f'<span style="margin-right:14px">{e(GAME_TITLES[g][0])}: {status_badge(state)}</span>'
                            for g, state in status.items())
        restart = (f'<form method="post" action="/admin/server" style="display:inline"><input type="hidden" name="csrf" value="{token}">'
                   f'<input type="hidden" name="action" value="restart"><button class="mini-btn" type="submit">Dienste neu starten</button></form>'
                   if portal_setup.supervised() else '<span class="muted">Neustart: nfs_online.py stop &amp;&amp; start</span>')
        body = f"""<div class="page">{self.admin_header(user, "server", message, error)}
<h2 style="margin-top:26px">Server</h2>
<div class="panel" style="margin-bottom:18px"><div class="adminbar"><div>{services}</div>{restart}</div>
<h3 style="margin-top:14px">Prüfung</h3><ul class="list">{check}</ul></div>
<form class="form" method="post" action="/admin/server" style="max-width:760px">
<input type="hidden" name="csrf" value="{token}"><input type="hidden" name="action" value="save">
<section class="steps1">{self._server_fields(request_host, values or {})}</section>
<p class="muted">Ändert sich Adresse oder Spiele, starten die Spiel-Dienste neu (laufende Rennen brechen ab) und die
Client-Pakete im Portal enthalten ab sofort die neue Adresse – Spieler müssen sie dann neu herunterladen.</p>
<div class="btns" style="margin-top:12px"><button class="btn p" style="--c:var(--acc)" type="submit"><span>Speichern</span></button></div>
</form></div>"""
        return layout(self.settings, "Server", body)

    def handle_admin_server(self, user: str, fields: dict[str, str], request_host: str | None) -> bytes:
        if fields.get("action") == "restart":
            if portal_setup.request_restart(self.settings.app_root):
                return self.page_restarting("Neustart", "Die Spiel-Dienste werden neu gestartet.", "/admin/server")
            return self.page_admin_server(user, request_host, error="Neustart ist nur im Docker-Container möglich.")
        try:
            values = self._parse_server_fields(fields)
            restarting, _ = self._apply_server_values(values, user)
        except ValueError as exc:
            return self.page_admin_server(user, request_host, error=str(exc), values=fields_to_values(fields))
        if restarting:
            return self.page_restarting("Gespeichert", "Einstellungen gespeichert – die Dienste starten mit der neuen Adresse.",
                                        "/admin/server")
        return self.page_admin_server(user, request_host, message="Einstellungen gespeichert.")

    def page_404(self) -> bytes:
        return layout(self.settings, "Nicht gefunden",
                      '<div class="page"><h1>404</h1><p class="muted">Diese Seite gibt es nicht. <a href="/">Zum Dashboard</a></p></div>')


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

def fields_to_values(fields: dict[str, str]) -> dict[str, object]:
    choice = fields.get("host_choice", "custom")
    return {
        "host": fields.get("host_custom", "") if choice == "custom" else choice,
        "games": [g for g in ("u2", "mw", "carbon") if fields.get(f"game_{g}") == "1"],
        "registration": fields.get("registration", ""),
        "invite_code": fields.get("invite_code", ""),
        "title": fields.get("title", ""),
    }


def make_handler(portal: Portal):
    class Handler(BaseHTTPRequestHandler):
        server_version = "NFSPortal/1.0"
        sys_version = ""

        def log_message(self, fmt: str, *args) -> None:  # noqa: D401 - quieter logs
            log.debug("%s %s", self.client_address[0], fmt % args)

        def _send(self, status: int, body: bytes, content_type: str = "text/html; charset=utf-8",
                  headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'unsafe-inline'; img-src 'self' data:; form-action 'self'")
            if content_type.startswith("text/html"):
                self.send_header("Cache-Control", "no-store")
            for key, value in (headers or {}).items():
                for item in (value if isinstance(value, list) else [value]):
                    self.send_header(key, item)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _client_ip(self) -> str:
            # Behind Nginx Proxy Manager the real client is in X-Forwarded-For,
            # but only trust it when the proxy itself connects from loopback/LAN.
            forwarded = self.headers.get("X-Forwarded-For", "")
            peer = self.client_address[0]
            if forwarded and (peer.startswith(("127.", "10.", "192.168.", "172."))):
                return forwarded.split(",")[0].strip()
            return peer

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_GET(self) -> None:  # noqa: N802
            try:
                self._route_get()
            except Exception:  # pragma: no cover - keep the portal alive
                log.exception("GET %s failed", self.path)
                self._send(500, layout(portal.settings, "Fehler",
                                       '<div class="page"><h1>Fehler</h1><p class="muted">Interner Fehler.</p></div>'))

        def _route_get(self) -> None:
            url = urlsplit(self.path)
            path = unquote(url.path).rstrip("/") or "/"
            query = parse_qs(url.query)
            if portal.setup_needed() and path not in {"/setup", "/favicon.ico", "/api/status"}:
                return self._redirect("/setup")
            if path == "/":
                return self._send(200, portal.page_home())
            if path == "/registrieren":
                return self._send(200, portal.page_register())
            if path == "/downloads":
                return self._send(200, portal.page_downloads())
            if path == "/api/status":
                return self._send(200, portal.api_status(), "application/json; charset=utf-8",
                                  {"Cache-Control": "no-store"})
            if path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")
            if path == "/setup":
                if not portal.setup_needed():
                    return self._redirect("/admin")
                if portal.setup_cookie_ok(self.headers.get("Cookie")):
                    return self._send(200, portal.page_setup(self.headers.get("Host")))
                return self._send(200, portal.page_setup_code())
            if path == "/diagnose":
                return self._send(200, portal.page_upload())
            if path.startswith("/admin/"):
                user = portal.admin.user(self.headers.get("Cookie"))
                if user is None:
                    return self._redirect("/admin")
                if path == "/admin/spieler":
                    return self._send(200, portal.page_admin_players(user))
                if path == "/admin/diagnose":
                    return self._send(200, portal.page_admin_diagnose(user))
                if path == "/admin/server":
                    return self._send(200, portal.page_admin_server(user, self.headers.get("Host")))
                if path.startswith("/admin/diagnose/download/"):
                    package = portal.diagnose.package_path(path.rsplit("/", 1)[1])
                    if package is not None:
                        return self._send(200, package.read_bytes(), "application/zip", {
                            "Content-Disposition": f'attachment; filename="{package.name}"',
                            "Cache-Control": "no-store",
                        })
                return self._send(404, portal.page_404())
            if path == "/admin":
                user = portal.admin.user(self.headers.get("Cookie"))
                if user is None:
                    return self._send(200, portal.page_admin_login())
                return self._send(200, portal.page_admin(user, message="News gespeichert – sie sind ab sofort im Spiel zu sehen." if query.get("ok") else ""))
            if path.startswith("/rangliste/"):
                game = path.split("/", 2)[2]
                if game in GAME_TITLES:
                    try:
                        category = int(query.get("k", ["-1"])[0])
                    except ValueError:
                        category = None
                    return self._send(200, portal.page_board(game, category))
            if path.startswith("/spieler/"):
                page = portal.page_player(path.split("/", 2)[2])
                if page is not None:
                    return self._send(200, page)
            if path.startswith("/download/"):
                game = path.split("/", 2)[2].removesuffix(".zip")
                if not portal.download_limit.allow(self._client_ip()):
                    return self._send(429, b"Too many downloads", "text/plain; charset=utf-8")
                built = portal.packages.build(game)
                if built is not None:
                    filename, data = built
                    return self._send(200, data, "application/zip", {
                        "Content-Disposition": f'attachment; filename="{filename}"',
                        "Cache-Control": "no-store",
                    })
            return self._send(404, portal.page_404())

        def _redirect(self, location: str, cookie: str | None = None) -> None:
            headers = {"Location": location}
            if cookie:
                headers["Set-Cookie"] = cookie
            self._send(303, b"", "text/plain; charset=utf-8", headers)

        def _secure(self) -> bool:
            return self.headers.get("X-Forwarded-Proto", "").casefold() == "https"

        def do_POST(self) -> None:  # noqa: N802
            try:
                path = urlsplit(self.path).path.rstrip("/")
                if path not in {"/registrieren", "/admin/login", "/admin/logout", "/admin/news",
                                "/admin/spieler", "/admin/diagnose", "/diagnose", "/admin/server",
                                "/setup", "/setup/code"}:
                    return self._send(404, portal.page_404())
                length = int(self.headers.get("Content-Length") or 0)
                if path == "/diagnose":
                    if length <= 0 or length > 9 * 1024 * 1024:
                        return self._send(413, portal.page_upload(error="Die Datei ist zu groß (max. 8 MB)."))
                    body = self.rfile.read(length)
                    content_type = self.headers.get("Content-Type", "")
                    return self._send(200, portal.handle_upload(content_type, body, self._client_ip()))
                if length <= 0 or length > 65536:
                    return self._send(413, b"Request too large", "text/plain; charset=utf-8")
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                fields = {key: values[0] for key, values in parse_qs(raw, keep_blank_values=True).items()}
                if path in {"/setup", "/setup/code"}:
                    if not portal.setup_needed():
                        return self._redirect("/admin")
                    if path == "/setup/code":
                        if not portal.login_limit.allow(self._client_ip()):
                            return self._send(429, portal.page_setup_code("Zu viele Versuche – bitte später erneut."))
                        given = fields.get("code", "").strip().upper()
                        expected = portal_setup.setup_token(portal.settings.app_root)
                        if not hmac.compare_digest(given, expected):
                            return self._send(200, portal.page_setup_code("Der Setup-Code stimmt nicht."))
                        return self._redirect("/setup", portal.setup_cookie())
                    if not portal.setup_cookie_ok(self.headers.get("Cookie")):
                        return self._redirect("/setup")
                    page, cookie = portal.handle_setup(fields, self.headers.get("Host"))
                    headers = {"Set-Cookie": [portal.admin.cookie(cookie, secure=self._secure()),
                                              "nfs_setup=; Path=/; Max-Age=0"]} if cookie else None
                    return self._send(200, page, headers=headers)
                if path == "/registrieren":
                    return self._send(200, portal.handle_register(fields, self._client_ip()))
                if path == "/admin/login":
                    if not portal.login_limit.allow(self._client_ip()):
                        return self._send(429, portal.page_admin_login(error="Zu viele Versuche - bitte später erneut."))
                    cookie, error = portal.admin.login(fields.get("name", "").strip(), fields.get("password", ""))
                    if cookie is None:
                        return self._send(200, portal.page_admin_login(error=error))
                    log.info("admin login: %s from %s", fields.get("name", ""), self._client_ip())
                    return self._redirect("/admin", portal.admin.cookie(cookie, secure=self._secure()))
                user = portal.admin.user(self.headers.get("Cookie"))
                if user is None or not portal.admin.csrf_ok(user, fields.get("csrf", "")):
                    return self._redirect("/admin", portal.admin.clear_cookie() if user is None else None)
                if path == "/admin/logout":
                    return self._redirect("/admin", portal.admin.clear_cookie())
                if path == "/admin/news":
                    portal.save_news(user, fields)
                    return self._redirect("/admin?ok=1")
                if path == "/admin/spieler":
                    return self._send(200, portal.handle_players(user, fields))
                if path == "/admin/diagnose":
                    return self._send(200, portal.handle_diagnose(user, fields))
                if path == "/admin/server":
                    return self._send(200, portal.handle_admin_server(user, fields, self.headers.get("Host")))
            except Exception:  # pragma: no cover
                log.exception("POST %s failed", self.path)
                self._send(500, b"Internal error", "text/plain; charset=utf-8")

    return Handler


def main() -> int:
    logging.basicConfig(level=os.environ.get("NFS_PORTAL_LOG_LEVEL", "INFO"),
                        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
    settings = Settings.load()
    portal = Portal(settings)
    server = ThreadingHTTPServer((settings.listen_host, settings.listen_port), make_handler(portal))
    server.daemon_threads = True
    log.info("Player portal listening on http://%s:%d (public host %s, registration=%s, invite=%s)",
             settings.listen_host, settings.listen_port, settings.public_host,
             "on" if settings.registration else "off", "yes" if settings.invite_code else "no")
    if portal.setup_needed():
        code = portal_setup.setup_token(settings.app_root)
        log.warning("Setup-Code: %s - open http://<server>:%d/setup to set up this server", code, settings.listen_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
