"""Server settings managed from the browser (setup wizard and admin tab).

``data/portal-settings.json`` holds what the administrator chose in the web
interface. It has priority over the defaults from docker-compose.yml:

* ``public_host`` / ``games`` - applied to config/server.toml and the client
  INIs (``nfs_online.py configure``) and exported by the Docker entrypoint as
  ``NFS_PUBLIC_HOST`` / ``NFS_GAMES`` before the services start;
* ``title`` / ``registration`` / ``invite_code`` - portal options.

Changing host or games needs a restart of the game services. Inside the
container the portal requests it by creating ``runtime/restart-request``; the
entrypoint's supervisor performs it within a few seconds.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

GAMES = ("u2", "mw", "carbon")
REGISTRATION_MODES = ("open", "code", "off")
HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")


def settings_file(app_root: Path) -> Path:
    return app_root / "data" / "portal-settings.json"


def load(app_root: Path) -> dict:
    try:
        value = json.loads(settings_file(app_root).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save(app_root: Path, values: dict) -> None:
    current = load(app_root)
    current.update(values)
    path = settings_file(app_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(current, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)
    try:
        os.chmod(path, 0o600)  # contains the invite code
    except OSError:
        pass


def setup_completed(app_root: Path, admins: set[str]) -> bool:
    return bool(admins) or bool(load(app_root).get("setup_completed"))


def setup_token(app_root: Path) -> str:
    """Code that proves the person running the setup can read the server log."""

    path = app_root / "data" / "setup-code.txt"
    try:
        value = path.read_text(encoding="utf-8").strip()
        if len(value) >= 8:
            return value
    except OSError:
        pass
    value = "-".join(secrets.token_hex(2).upper() for _ in range(3))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return value


def clear_setup_token(app_root: Path) -> None:
    (app_root / "data" / "setup-code.txt").unlink(missing_ok=True)


def validate_host(value: str) -> str:
    host = value.strip()
    if not host:
        raise ValueError("Bitte eine Server-Adresse angeben.")
    if ":" in host or "/" in host or " " in host:
        raise ValueError("Nur IP oder Hostname angeben – ohne http:// und ohne Port.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not HOST_RE.fullmatch(host):
            raise ValueError("Das ist keine gültige IP-Adresse oder kein gültiger Hostname.") from None
        return host
    if address.version != 4:
        raise ValueError("Die Spiele können nur IPv4-Adressen.")
    if address.is_unspecified:
        raise ValueError("0.0.0.0 ist keine Adresse, mit der sich Spieler verbinden können.")
    return host


def host_suggestions(request_host: str | None) -> list[tuple[str, str]]:
    """(address, explanation) candidates for the public host field."""

    result: list[tuple[str, str]] = []

    def add(value: str, label: str) -> None:
        if value and value not in [item[0] for item in result]:
            result.append((value, label))

    if request_host:
        host = request_host.rsplit(":", 1)[0].strip("[]") if request_host.count(":") <= 1 else request_host
        try:
            address = ipaddress.ip_address(host)
            if address.version == 4 and not address.is_loopback:
                add(host, "die Adresse, über die du diese Seite gerade aufrufst")
        except ValueError:
            if HOST_RE.fullmatch(host) and host != "localhost":
                add(host, "der Name, über den du diese Seite gerade aufrufst")
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 9))  # no packet is sent for UDP connect
            local = probe.getsockname()[0]
        finally:
            probe.close()
        if not ipaddress.ip_address(local).is_loopback:
            add(local, "LAN-Adresse dieses Servers")
    except OSError:
        pass
    return result


def apply_server_settings(app_root: Path, host: str, games: list[str]) -> tuple[bool, str]:
    """Write host/games into config/server.toml and the client INIs."""

    command = [sys.executable, str(app_root / "nfs_online.py"), "configure",
               "--public-host", host, "--games", ",".join(games)]
    env = dict(os.environ, NFS_PUBLIC_HOST=host, NFS_GAMES=",".join(games))
    result = subprocess.run(command, cwd=str(app_root), env=env, capture_output=True, text=True, timeout=60)
    output = (result.stdout + result.stderr).strip()
    return result.returncode == 0, output


def lint(app_root: Path, host: str, games: list[str]) -> list:
    """Configuration findings as they would be with the new host/games."""

    from common.config import read_configuration_file
    from common.config_lint import lint_configuration

    values = read_configuration_file(app_root / "config" / "server.toml")
    values["global"]["PUBLIC_HOST"] = host
    values["global"]["DEFAULT_GAMES"] = ",".join(games)
    return lint_configuration(values, games=games)


def supervised() -> bool:
    return os.environ.get("NFS_SUPERVISED") == "1"


def request_restart(app_root: Path) -> bool:
    if not supervised():
        return False
    runtime = app_root / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    # "not before" time: lets the portal finish answering the current request
    (runtime / "restart-request").write_text(str(time.time() + 3.0), encoding="utf-8")
    return True
