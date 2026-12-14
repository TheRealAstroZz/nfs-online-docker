"""Admin back-end: player management and diagnose sessions."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

MAX_LOG_BYTES = 40 * 1024 * 1024      # per server log inside a package
MAX_UPLOAD_BYTES = 8 * 1024 * 1024    # per client log upload
MAX_UPLOADS = 40
_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")
_SECRET_LINE = re.compile(r'^(\s*IPC_SECRET\s*=\s*).*$', re.MULTILINE)


# --------------------------------------------------------------------------- #
# Players
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class PlayerRow:
    name: str
    personas: tuple[str, ...]
    email: str
    enabled: bool
    banned: bool
    online_game: str
    admin: bool


class PlayerAdmin:
    ACTIONS = {"kick", "ban", "unban", "disable", "enable", "password", "admin-on", "admin-off"}

    def __init__(self, database_factory, data_root: Path, online_players, load_admins, save_admins) -> None:
        self._database = database_factory
        self.data_root = data_root
        self._online = online_players
        self._load_admins = load_admins
        self._save_admins = save_admins

    def rows(self) -> list[PlayerRow]:
        online = {}
        for player in self._online():
            online[player.persona.casefold()] = player.game
        admins = self._load_admins(self.data_root)
        result = []
        for account in self._database().accounts():
            game = next((online[p.casefold()] for p in account.personas if p.casefold() in online), "")
            result.append(PlayerRow(
                account.account_name, tuple(account.personas), account.email or "",
                bool(account.enabled), bool(account.banned), game,
                account.account_name.casefold() in admins,
            ))
        result.sort(key=lambda row: (row.online_game == "", row.name.casefold()))
        return result

    def apply(self, actor: str, action: str, name: str, value: str = "") -> str:
        if action not in self.ACTIONS:
            raise ValueError("Unbekannte Aktion.")
        database = self._database()
        account = database.resolve_account(name)
        if account is None:
            raise ValueError(f"Account {name} gibt es nicht.")
        target = account.account_name
        self_target = target.casefold() == actor.casefold()
        if self_target and action in {"ban", "disable", "admin-off"}:
            raise ValueError("Das kannst du nicht bei deinem eigenen Account machen.")
        if action == "kick":
            database.kick(target)
            return f"{target} wurde vom Server getrennt."
        if action == "ban":
            database.set_banned(target, True)
            return f"{target} ist gesperrt und wurde getrennt."
        if action == "unban":
            database.set_banned(target, False)
            return f"{target} ist entsperrt."
        if action == "disable":
            database.set_enabled(target, False)
            return f"{target} ist deaktiviert."
        if action == "enable":
            database.set_enabled(target, True)
            return f"{target} ist wieder aktiv."
        if action == "password":
            if not re.fullmatch(r"[\x21-\x7e]{4,15}", value or ""):
                raise ValueError("Neues Passwort: 4–15 Zeichen, keine Leerzeichen/Umlaute.")
            database.set_password(target, value)
            return f"Neues Passwort für {target} gesetzt."
        admins = {item for item in self._admin_names()}
        if action == "admin-on":
            admins.add(target)
            self._save_admins(self.data_root, sorted(admins))
            return f"{target} ist jetzt Portal-Admin."
        admins = {item for item in admins if item.casefold() != target.casefold()}
        self._save_admins(self.data_root, sorted(admins))
        return f"{target} ist kein Portal-Admin mehr."

    def _admin_names(self) -> list[str]:
        try:
            payload = json.loads((self.data_root / "portal-admins.json").read_text(encoding="utf-8"))
            return [str(name) for name in payload.get("admins", [])]
        except (OSError, ValueError, AttributeError):
            return []


# --------------------------------------------------------------------------- #
# Diagnose sessions
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Session:
    started: float
    started_by: str
    offsets: dict
    uploads: tuple[dict, ...]


@dataclass(frozen=True)
class Package:
    path: Path
    created: float
    size: int


class Diagnose:
    def __init__(self, app_root: Path, account_db: Path, version: str = "") -> None:
        self.app_root = app_root
        self.root = app_root / "data" / "diagnose"
        self.account_db = account_db
        self.version = version
        self._lock = threading.Lock()

    @property
    def _state(self) -> Path:
        return self.root / "session.json"

    @property
    def _uploads(self) -> Path:
        return self.root / "uploads"

    def _logs(self) -> list[Path]:
        return sorted((self.app_root / "logs").glob("*.log"))

    def session(self) -> Session | None:
        try:
            payload = json.loads(self._state.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return Session(float(payload["started"]), str(payload.get("started_by", "")),
                       dict(payload.get("offsets", {})), tuple(payload.get("uploads", [])))

    def start(self, user: str) -> Session:
        with self._lock:
            if self.session() is not None:
                return self.session()
            self.root.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(self._uploads, ignore_errors=True)
            offsets = {path.name: path.stat().st_size for path in self._logs()}
            payload = {"started": time.time(), "started_by": user, "offsets": offsets, "uploads": []}
            self._state.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return self.session()

    def cancel(self) -> None:
        with self._lock:
            self._state.unlink(missing_ok=True)
            shutil.rmtree(self._uploads, ignore_errors=True)

    def add_upload(self, player: str, filename: str, data: bytes) -> str:
        session = self.session()
        if session is None:
            raise ValueError("Gerade läuft keine Diagnose-Session.")
        if not data:
            raise ValueError("Die Datei ist leer.")
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError("Die Datei ist zu groß (max. 8 MB).")
        if len(session.uploads) >= MAX_UPLOADS:
            raise ValueError("Es wurden schon zu viele Dateien hochgeladen.")
        sample = data[:8192]
        binary = sum(1 for byte in sample if byte < 9 or 13 < byte < 32)
        if b"\x00" in sample or binary > len(sample) * 0.05:
            raise ValueError("Bitte nur Text-Logs (.log/.txt) hochladen.")
        player = re.sub(r"[^A-Za-z0-9_-]+", "_", player.strip()).strip("_")[:20] or "spieler"
        name = _SAFE.sub("_", Path(filename).name)[:60] or "client.log"
        with self._lock:
            self._uploads.mkdir(parents=True, exist_ok=True)
            stored = f"{len(session.uploads) + 1:02d}-{player}-{name}"
            (self._uploads / stored).write_bytes(data)
            payload = json.loads(self._state.read_text(encoding="utf-8"))
            payload["uploads"].append({"file": stored, "player": player, "size": len(data), "at": time.time()})
            self._state.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return stored

    def finish(self, user: str, notes: str, extra: dict[str, str] | None = None) -> Package:
        session = self.session()
        if session is None:
            raise ValueError("Es läuft keine Diagnose-Session.")
        ended = time.time()
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(session.started))
        target = self.root / f"diagnose-{stamp}.zip"
        with self._lock, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            info = {
                "started": _iso(session.started), "ended": _iso(ended),
                "started_by": session.started_by, "finished_by": user,
                "version": self.version, "uploads": list(session.uploads),
            }
            archive.writestr("session.json", json.dumps(info, indent=2, ensure_ascii=False))
            archive.writestr("NOTIZEN.txt", (notes.strip() or "(keine Notizen)") + "\n")
            for path in self._logs():
                archive.writestr(f"server-logs/{path.name}", _read_since(path, int(session.offsets.get(path.name, 0))))
            config = self.app_root / "config" / "server.toml"
            if config.is_file():
                archive.writestr("config/server.toml", _SECRET_LINE.sub(r'\1"<redacted>"', config.read_text(encoding="utf-8")))
            archive.writestr("races.json", json.dumps(self._races_since(session.started), indent=2, ensure_ascii=False))
            carbon_results = self.app_root / "data" / "carbon" / "carbon_race_results.jsonl"
            if carbon_results.is_file():
                archive.writestr("carbon_race_results.jsonl", _tail(carbon_results, 2 * 1024 * 1024))
            for upload in session.uploads:
                path = self._uploads / upload["file"]
                if path.is_file():
                    archive.write(path, f"client-logs/{upload['file']}")
            for name, text in (extra or {}).items():
                archive.writestr(name, text)
        self.cancel()
        return Package(target, target.stat().st_mtime, target.stat().st_size)

    def packages(self) -> list[Package]:
        if not self.root.is_dir():
            return []
        return sorted((Package(p, p.stat().st_mtime, p.stat().st_size) for p in self.root.glob("diagnose-*.zip")),
                      key=lambda item: item.created, reverse=True)

    def package_path(self, name: str) -> Path | None:
        if not re.fullmatch(r"diagnose-[0-9]{8}-[0-9]{4,6}\.zip", name):
            return None
        path = self.root / name
        return path if path.is_file() else None

    def delete(self, name: str) -> bool:
        path = self.package_path(name)
        if path is None:
            return False
        path.unlink()
        return True

    def _races_since(self, started: float) -> list[dict]:
        if not self.account_db.is_file():
            return []
        try:
            connection = sqlite3.connect(f"file:{self.account_db}?mode=ro", uri=True, timeout=5)
            connection.row_factory = sqlite3.Row
            try:
                races = connection.execute(
                    "SELECT * FROM game_races WHERE updated_at >= ? ORDER BY created_at", (started - 60,)
                ).fetchall()
                result = []
                for race in races:
                    results = connection.execute(
                        """SELECT p.display_name AS persona, r.outcome, r.place, r.disconnected, r.elapsed_ms,
                                  r.best_lap_ms, r.source, r.metadata_json, r.reported_at
                             FROM game_race_results AS r JOIN personas AS p ON p.persona_id = r.persona_id
                            WHERE r.race_id = ? ORDER BY r.place""",
                        (race["race_id"],),
                    ).fetchall()
                    entry = {key: race[key] for key in race.keys()}
                    entry["results"] = [dict(row) for row in results]
                    result.append(entry)
                return result
            finally:
                connection.close()
        except sqlite3.Error as exc:
            return [{"error": str(exc)}]


def _iso(timestamp: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))


def _read_since(path: Path, offset: int) -> bytes:
    size = path.stat().st_size
    if offset > size:  # log was rotated/truncated during the session
        offset = 0
    start = max(offset, size - MAX_LOG_BYTES)
    with path.open("rb") as handle:
        handle.seek(start)
        data = handle.read()
    if start > offset:
        data = b"[... gekuerzt: nur die letzten 40 MB ...]\n" + data
    return data


def _tail(path: Path, limit: int) -> bytes:
    size = path.stat().st_size
    with path.open("rb") as handle:
        handle.seek(max(0, size - limit))
        return handle.read()


def parse_multipart(content_type: str, body: bytes) -> dict[str, tuple[str, bytes]]:
    """Minimal multipart/form-data parser: {field: (filename, data)}."""

    from email.parser import BytesParser
    from email.policy import HTTP

    message = BytesParser(policy=HTTP).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
    )
    fields: dict[str, tuple[str, bytes]] = {}
    if not message.is_multipart():
        return fields
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        filename = part.get_filename() or ""
        payload = part.get_payload(decode=True) or b""
        fields[str(name)] = (filename, payload)
    return fields
