"""Cross-option configuration checks with actionable messages.

``validate_configuration`` (common.config) rejects individually invalid values
and stops at the first problem. This module looks at the configuration as a
whole and reports *every* finding at once:

* errors   - the server cannot start like this (e.g. two services on one port);
* warnings - it starts, but probably not the way the administrator intended
  (loopback public host, admin pages exposed, open authentication, ...).

It never raises for bad input; malformed values are reported as findings.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from typing import Iterable, Mapping

from common.config import ConfigurationError, normalize_games, validate_configuration

ERROR = "error"
WARNING = "warning"

#: Most Wanted always uses four relay channels (classic/app.py).
MW_MAX_RELAY_PLAYERS = 4

_SECTION_NAMES = {"global": "server", "u2": "underground2", "mw": "most_wanted", "carbon": "carbon"}
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


@dataclass(frozen=True)
class Finding:
    level: str
    key: str
    message: str

    def render(self) -> str:
        label = "ERROR" if self.level == ERROR else "WARNING"
        return f"{label} [{self.key}] {self.message}" if self.key else f"{label} {self.message}"


@dataclass(frozen=True)
class Listener:
    protocol: str  # "tcp" | "udp"
    host: str
    port: int
    key: str       # e.g. "carbon.MAD_LISTEN"


def _key(scope: str, key: str) -> str:
    return f"{_SECTION_NAMES.get(scope, scope)}.{key}"


def _endpoint(value: str) -> tuple[str, int] | None:
    text = str(value or "").strip()
    if ":" not in text:
        return None
    host, port = text.rsplit(":", 1)
    try:
        number = int(port)
    except ValueError:
        return None
    if not 1 <= number <= 65535:
        return None
    return host.strip().strip("[]") or "0.0.0.0", number


def _int(value: str, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _truthy(value: str) -> bool:
    return str(value).strip().casefold() in {"1", "true", "yes", "on"}


def _games(values: Mapping[str, Mapping[str, str]], games: Iterable[str] | None) -> tuple[str, ...]:
    try:
        if games is not None:
            return normalize_games(tuple(games), allow_empty=True)
        return normalize_games(values["global"]["DEFAULT_GAMES"], allow_empty=True)
    except ConfigurationError:
        return ("u2", "mw", "carbon")


def race_relay_channels(values: Mapping[str, Mapping[str, str]], games: Iterable[str]) -> int:
    selected = set(games)
    return max(
        _int(values["u2"].get("GAME_MAX_PLAYERS", "6"), 6) if "u2" in selected else 0,
        MW_MAX_RELAY_PLAYERS if "mw" in selected else 0,
        1,
    )


def listeners(
    values: Mapping[str, Mapping[str, str]], games: Iterable[str] | None = None
) -> list[Listener]:
    """Every socket the selected games will open, derived from the config."""

    selected = _games(values, games)
    result: list[Listener] = []

    def add(protocol: str, scope: str, key: str, count: int = 1) -> None:
        endpoint = _endpoint(values[scope].get(key, ""))
        if endpoint is None:
            return
        host, port = endpoint
        for offset in range(count):
            if port + offset <= 65535:
                result.append(Listener(protocol, host, port + offset, _key(scope, key)))

    add("tcp", "global", "MESSENGER_LISTEN")
    add("tcp", "global", "MESSENGER_IPC_LISTEN")
    if {"u2", "mw"} & set(selected):
        add("tcp", "global", "WEB_LISTEN")
        add("udp", "global", "RACE_RELAY_LISTEN", race_relay_channels(values, selected))
    if "u2" in selected:
        add("tcp", "u2", "BOOTSTRAP_LISTEN")
        add("tcp", "u2", "LOBBY_LISTEN")
    if "mw" in selected:
        add("tcp", "mw", "BOOTSTRAP_LISTEN")
        add("tcp", "mw", "LOBBY_LISTEN")
    if "carbon" in selected:
        add("tcp", "carbon", "FESL_LISTEN")
        add("tcp", "carbon", "THEATER_LISTEN")
        add("udp", "carbon", "RACE_LISTEN")
        add("tcp", "carbon", "MAD_LISTEN")
        if _truthy(values["carbon"].get("DLC_STORE_ENABLED", "true")):
            add("tcp", "carbon", "DLC_STORE_LISTEN")
    return result


def _overlaps(a: Listener, b: Listener) -> bool:
    if a.protocol != b.protocol or a.port != b.port:
        return False
    wildcard = {"0.0.0.0", "::", ""}
    return a.host in wildcard or b.host in wildcard or a.host == b.host


# Public port <-> listen port pairs that clients use directly.
_PUBLIC_PAIRS = (
    ("global", "MESSENGER_LISTEN", "MESSENGER_PUBLIC_PORT", None),
    ("global", "WEB_LISTEN", "WEB_PUBLIC_PORT", {"u2", "mw"}),
    ("global", "RACE_RELAY_LISTEN", "RACE_RELAY_PUBLIC_PORT", {"u2", "mw"}),
    ("u2", "BOOTSTRAP_LISTEN", "BOOTSTRAP_PUBLIC_PORT", {"u2"}),
    ("u2", "LOBBY_LISTEN", "LOBBY_PUBLIC_PORT", {"u2"}),
    ("mw", "BOOTSTRAP_LISTEN", "BOOTSTRAP_PUBLIC_PORT", {"mw"}),
    ("mw", "LOBBY_LISTEN", "LOBBY_PUBLIC_PORT", {"mw"}),
    ("carbon", "FESL_LISTEN", "FESL_PUBLIC_PORT", {"carbon"}),
    ("carbon", "THEATER_LISTEN", "THEATER_PUBLIC_PORT", {"carbon"}),
    ("carbon", "RACE_LISTEN", "RACE_PUBLIC_PORT", {"carbon"}),
    ("carbon", "MAD_LISTEN", "MAD_PUBLIC_PORT", {"carbon"}),
)


def lint_configuration(
    values: Mapping[str, Mapping[str, str]],
    *,
    games: Iterable[str] | None = None,
) -> list[Finding]:
    findings: list[Finding] = []
    try:
        validate_configuration({scope: dict(section) for scope, section in values.items()})
    except ConfigurationError as exc:
        findings.append(Finding(ERROR, "", str(exc)))

    selected = _games(values, games)
    if not selected:
        findings.append(Finding(ERROR, "server.DEFAULT_GAMES", "no game is enabled"))

    # -- port collisions -------------------------------------------------------
    sockets = listeners(values, selected)
    reported: set[tuple[str, str]] = set()
    for index, first in enumerate(sockets):
        for second in sockets[index + 1:]:
            if first.key == second.key or not _overlaps(first, second):
                continue
            pair = tuple(sorted((first.key, second.key)))
            if pair in reported:
                continue
            reported.add(pair)
            findings.append(Finding(
                ERROR, first.key,
                f"{first.protocol.upper()} port {first.port} is also used by {second.key}; "
                "every service needs its own port",
            ))

    # -- public host --------------------------------------------------------------
    public_host = str(values["global"].get("PUBLIC_HOST", "")).strip()
    if public_host.casefold() in _LOOPBACK:
        findings.append(Finding(
            WARNING, "server.PUBLIC_HOST",
            f"{public_host} is only reachable from this machine, other players cannot connect; "
            "set the LAN IP or DNS name (nfs_online.py configure --public-host ...)",
        ))
    else:
        try:
            address = ipaddress.ip_address(public_host)
            if address.is_unspecified:
                findings.append(Finding(ERROR, "server.PUBLIC_HOST",
                                        "0.0.0.0 is not an address clients can connect to"))
        except ValueError:
            pass

    # -- exposure of internal endpoints -------------------------------------------
    dlc = _endpoint(values["carbon"].get("DLC_STORE_LISTEN", ""))
    if ("carbon" in selected and dlc and dlc[0] not in _LOOPBACK
            and _truthy(values["carbon"].get("DLC_STORE_ENABLED", "true"))):
        findings.append(Finding(
            WARNING, "carbon.DLC_STORE_LISTEN",
            "the DLC page is exposed without HTTPS; keep it on 127.0.0.1 and "
            "publish it through an HTTPS reverse proxy",
        ))

    # -- authentication -------------------------------------------------------------
    if str(values["global"].get("AUTH_MODE", "")).strip().casefold() == "open":
        findings.append(Finding(
            WARNING, "server.AUTH_MODE",
            "\"open\" accepts any password - anyone can log in as any player",
        ))
    if _truthy(values["global"].get("AUTH_AUTO_ENROLL", "false")):
        findings.append(Finding(
            WARNING, "server.AUTH_AUTO_ENROLL",
            "unknown logins create accounts automatically (a typo creates a new account)",
        ))
    if _int(values["global"].get("AUTH_LOCKOUT_SECONDS", "300"), 300) == 0:
        findings.append(Finding(WARNING, "server.AUTH_LOCKOUT_SECONDS",
                                "0 disables the lockout after failed passwords"))

    # -- public ports differing from listen ports --------------------------------------
    for scope, listen_key, public_key, required in _PUBLIC_PAIRS:
        if required is not None and not (required & set(selected)):
            continue
        endpoint = _endpoint(values[scope].get(listen_key, ""))
        public = _int(values[scope].get(public_key, ""), -1)
        if endpoint and public > 0 and endpoint[1] != public:
            findings.append(Finding(
                WARNING, _key(scope, public_key),
                f"clients are told to use port {public} but the server listens on {endpoint[1]}; "
                "this only works if a router/NAT forwards that port",
            ))

    # -- relay range ----------------------------------------------------------------------
    relay = _endpoint(values["global"].get("RACE_RELAY_LISTEN", ""))
    if relay and {"u2", "mw"} & set(selected):
        channels = race_relay_channels(values, selected)
        if relay[1] + channels - 1 > 65535:
            findings.append(Finding(ERROR, "server.RACE_RELAY_LISTEN",
                                    f"the {channels} relay ports starting at {relay[1]} exceed 65535"))
    return findings


def busy_ports(sockets: Iterable[Listener]) -> list[Listener]:
    """Listeners whose port is already taken by another program right now."""

    busy: list[Listener] = []
    for listener in sockets:
        kind = socket.SOCK_DGRAM if listener.protocol == "udp" else socket.SOCK_STREAM
        host = "0.0.0.0" if listener.host in {"", "::"} else listener.host
        if host == "localhost":
            host = "127.0.0.1"
        probe = socket.socket(socket.AF_INET, kind)
        try:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((host, listener.port))
        except OSError:
            busy.append(listener)
        finally:
            probe.close()
    return busy
