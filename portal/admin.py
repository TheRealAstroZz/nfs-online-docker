"""Portal administration: login with a game account, in-game news editor.

Administrators are game accounts listed in ``data/portal-admins.json``
(managed with ``nfs_online.py portal-admin add NAME``) or in the environment
variable ``NFS_PORTAL_ADMINS`` (comma separated). They log in with their normal
game password; the account database's lockout protects against guessing.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Callable

SESSION_COOKIE = "nfs_admin"
SESSION_SECONDS = 12 * 3600


def load_secret(data_root: Path) -> bytes:
    """Persistent signing key so admin sessions survive portal restarts."""

    path = data_root / "portal-secret.key"
    try:
        value = path.read_bytes()
        if len(value) >= 32:
            return value
    except OSError:
        pass
    value = secrets.token_bytes(32)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
        os.chmod(path, 0o600)
    except OSError:
        pass  # fall back to an in-memory key
    return value


def admins_file(data_root: Path) -> Path:
    return data_root / "portal-admins.json"


def load_admins(data_root: Path) -> set[str]:
    names = {name.strip().casefold() for name in os.environ.get("NFS_PORTAL_ADMINS", "").split(",") if name.strip()}
    try:
        payload = json.loads(admins_file(data_root).read_text(encoding="utf-8"))
        names |= {str(name).strip().casefold() for name in payload.get("admins", []) if str(name).strip()}
    except (OSError, ValueError, AttributeError):
        pass
    return names


def save_admins(data_root: Path, names: list[str]) -> None:
    path = admins_file(data_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps({"admins": sorted(set(names), key=str.casefold)}, indent=2), encoding="utf-8")
    os.replace(temporary, path)


class AdminSessions:
    def __init__(self, secret: bytes, data_root: Path,
                 authenticate: Callable[[str, str], tuple[bool, str, str]]) -> None:
        self.secret = secret
        self.data_root = data_root
        self._authenticate = authenticate

    def _sign(self, payload: str) -> str:
        return hmac.new(self.secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()

    def configured(self) -> bool:
        return bool(load_admins(self.data_root))

    def login(self, name: str, password: str) -> tuple[str | None, str]:
        """Return (cookie value, message). The cookie is None on failure."""

        accepted, canonical, reason = self._authenticate(name, password)
        if not accepted:
            if reason in {"locked", "rate-limited"}:
                return None, "Zu viele Fehlversuche - bitte ein paar Minuten warten."
            return None, "Name oder Passwort falsch."
        if canonical.casefold() not in load_admins(self.data_root):
            return None, "Dieser Account ist kein Portal-Admin."
        expires = int(time.time()) + SESSION_SECONDS
        payload = f"{canonical}|{expires}|{secrets.token_hex(8)}"
        token = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")
        return f"{token}.{self._sign(payload)}", ""

    def user(self, cookie_header: str | None) -> str | None:
        if not cookie_header:
            return None
        value = ""
        for part in cookie_header.split(";"):
            key, _, raw = part.strip().partition("=")
            if key == SESSION_COOKIE:
                value = raw
        token, _, signature = value.partition(".")
        try:
            payload = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
        if not hmac.compare_digest(self._sign(payload), signature):
            return None
        name, _, rest = payload.partition("|")
        expires, _, _ = rest.partition("|")
        if not expires.isdigit() or int(expires) < time.time():
            return None
        if name.casefold() not in load_admins(self.data_root):
            return None  # admin rights were revoked
        return name

    def csrf(self, user: str) -> str:
        return self._sign("csrf|" + user)[:32]

    def csrf_ok(self, user: str, token: str) -> bool:
        return hmac.compare_digest(self.csrf(user), token or "")

    @staticmethod
    def cookie(value: str, *, secure: bool) -> str:
        flags = f"; Path=/; Max-Age={SESSION_SECONDS}; HttpOnly; SameSite=Strict"
        return f"{SESSION_COOKIE}={value}{flags}{'; Secure' if secure else ''}"

    @staticmethod
    def clear_cookie() -> str:
        return f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
