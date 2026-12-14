#!/usr/bin/env python3
"""Container entrypoint and supervisor for NFS Online Server.

Responsibilities
----------------
* seed empty volumes (config, data, clients) from the defaults baked into the
  image, and add new default files after an upgrade without overwriting
  anything the administrator changed;
* clear stale runtime state left behind by a previous container;
* apply ``NFS_PUBLIC_HOST`` to ``config/server.toml`` and the client INIs;
* start the selected games in daemon mode;
* stream every service log to stdout so ``docker logs`` shows the server;
* watch the service processes: if one dies, stop the rest and exit non-zero so
  Docker's restart policy brings the whole server back in a clean state;
* on SIGTERM/SIGINT (``docker stop``) shut the services down gracefully.

``entrypoint.py --healthcheck`` is used by the Docker HEALTHCHECK.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

APP = Path(os.environ.get("NFS_APP_ROOT", "/app"))
DEFAULTS = Path(os.environ.get("NFS_DEFAULTS_ROOT", "/opt/nfs-defaults"))
LAUNCHER = APP / "nfs_online.py"
RUNTIME = APP / "runtime"
LOGS = APP / "logs"
PID_FILE = RUNTIME / "services.json"
SEEDED_DIRS = ("config", "data", "clients")
POLL_SECONDS = float(os.environ.get("NFS_SUPERVISOR_POLL", "5"))
BACKUP_KEEP = int(os.environ.get("NFS_BACKUP_KEEP", "14"))
BACKUP_INTERVAL = float(os.environ.get("NFS_BACKUP_INTERVAL_HOURS", "24")) * 3600

_stop_requested = threading.Event()


def say(message: str) -> None:
    print(f"[docker] {message}", flush=True)


def launcher(*arguments: str, check: bool = True) -> int:
    result = subprocess.run([sys.executable, str(LAUNCHER), *arguments], cwd=str(APP))
    if check and result.returncode != 0:
        raise SystemExit(f"[docker] 'nfs_online.py {' '.join(arguments)}' failed ({result.returncode})")
    return result.returncode


# --------------------------------------------------------------------------- #
# Volume seeding
# --------------------------------------------------------------------------- #

# Build artefacts that always follow the installed code version (never edited
# by the administrator), so an update must replace them.
ALWAYS_UPDATE_SUFFIXES = (".asi",)


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.stat().st_size == b.stat().st_size and a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def seed_tree(source: Path, target: Path) -> int:
    """Copy files that do not exist yet in *target*. Returns the number copied.

    Client plug-in binaries (*.asi) are additionally refreshed when the
    shipped version differs, so players always download the current build.
    """

    copied = 0
    if not source.is_dir():
        return 0
    for item in source.rglob("*"):
        relative = item.relative_to(source)
        destination = target / relative
        if item.is_dir():
            destination.mkdir(parents=True, exist_ok=True)
        elif not destination.exists() or (
            item.suffix.lower() in ALWAYS_UPDATE_SUFFIXES and not _same_file(item, destination)
        ):
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, destination)
            copied += 1
            if relative.as_posix() == "server.toml":
                _apply_container_defaults(destination)
    return copied


def _apply_container_defaults(config: Path) -> None:
    """Adjust a freshly seeded server.toml for typical home servers."""

    text = config.read_text(encoding="utf-8")
    # 8081 is used by many self-hosted apps; the DLC page is loopback-only anyway.
    text = text.replace('DLC_STORE_LISTEN = "127.0.0.1:8081"', 'DLC_STORE_LISTEN = "127.0.0.1:18081"')
    config.write_text(text, encoding="utf-8")


LOG_ROTATE_BYTES = int(float(os.environ.get("NFS_LOG_ROTATE_MB", "25")) * 1024 * 1024)


def rotate_logs() -> None:
    """Keep each service log below NFS_LOG_ROTATE_MB (one old generation, *.log.1)."""

    for path in LOGS.glob("*.log"):
        try:
            if path.stat().st_size > LOG_ROTATE_BYTES:
                # copy + truncate: the services keep their O_APPEND handles open
                shutil.copyfile(path, path.with_name(path.name + ".1"))
                with path.open("r+b") as handle:
                    handle.truncate(0)
                say(f"rotated {path.name}")
        except OSError:
            pass


def seed_volumes() -> None:
    for name in SEEDED_DIRS:
        target = APP / name
        target.mkdir(parents=True, exist_ok=True)
        copied = seed_tree(DEFAULTS / name, target)
        if copied:
            say(f"seeded {copied} default file(s) into {name}/")
    RUNTIME.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    rotate_logs()
    version = APP / "docker" / "VERSION"
    if version.is_file():
        say("code version: " + version.read_text(encoding="utf-8").strip())


# --------------------------------------------------------------------------- #
# Process state
# --------------------------------------------------------------------------- #

def read_services() -> dict[str, int]:
    try:
        state = json.loads(PID_FILE.read_text(encoding="utf-8"))
        services = state.get("services", {})
        return {str(k): int(v) for k, v in services.items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # A zombie still answers kill(0); treat it as dead.
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


def healthcheck() -> int:
    services = read_services()
    if not services:
        print("unhealthy: no services registered")
        return 1
    dead = [name for name, pid in services.items() if not alive(pid)]
    if dead:
        print("unhealthy: stopped service(s): " + ", ".join(dead))
        return 1
    print("healthy: " + ", ".join(f"{n}={p}" for n, p in services.items()))
    return 0


# --------------------------------------------------------------------------- #
# Log streaming
# --------------------------------------------------------------------------- #

def follow_logs(start_offsets: dict[Path, int]) -> None:
    offsets = dict(start_offsets)
    while not _stop_requested.is_set():
        for path in sorted(LOGS.glob("*.log")):
            label = path.stem
            try:
                size = path.stat().st_size
            except OSError:
                continue
            offset = offsets.get(path, 0)
            if size < offset:  # truncated / rotated
                offset = 0
            if size == offset:
                offsets[path] = offset
                continue
            try:
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    handle.seek(offset)
                    chunk = handle.read()
                    offsets[path] = handle.tell()
            except OSError:
                continue
            for line in chunk.splitlines():
                print(f"{label:<9}| {line}", flush=True)
        _stop_requested.wait(0.5)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# Port pre-flight check
# --------------------------------------------------------------------------- #

def _endpoint(value: object) -> tuple[str, int] | None:
    text = str(value or "").strip()
    host, _, port = text.rpartition(":")
    if not port.isdigit():
        return None
    return (host.strip("[]") or "0.0.0.0"), int(port)


def busy_ports() -> list[str]:
    """Ports from config/server.toml (and the portal) already taken on this host."""

    sys.path.insert(0, str(APP / "server"))
    from common.config import read_configuration_file
    from common.config_lint import Listener, busy_ports as probe, listeners

    try:
        configuration = read_configuration_file(APP / "config" / "server.toml")
    except Exception as exc:  # reported again, with details, by 'nfs_online.py check'
        say(f"cannot read config/server.toml for the port check: {exc}")
        return []
    games_env = os.environ.get("NFS_GAMES", "").strip()
    games = None
    if games_env:
        games = ("u2", "mw", "carbon") if games_env == "all" else tuple(g.strip() for g in games_env.split(","))
    wanted = listeners(configuration, games)
    if portal_enabled():
        endpoint = _endpoint(os.environ.get("NFS_PORTAL_LISTEN", "0.0.0.0:20980"))
        if endpoint:
            wanted.append(Listener("tcp", endpoint[0], endpoint[1], "NFS_PORTAL_LISTEN"))
    return [f"{item.protocol.upper()} {item.host}:{item.port} ({item.key})" for item in probe(wanted)]


# --------------------------------------------------------------------------- #
# Player portal
# --------------------------------------------------------------------------- #

def portal_enabled() -> bool:
    return os.environ.get("NFS_PORTAL", "on").strip().casefold() not in {"off", "false", "0", "no"}


class PortalProcess:
    def __init__(self) -> None:
        self.process: subprocess.Popen | None = None
        self.restarts = 0

    def start(self) -> None:
        handle = (LOGS / "portal.log").open("a", encoding="utf-8", buffering=1)
        env = dict(os.environ, PYTHONPATH=str(APP), NFS_APP_ROOT=str(APP))
        self.process = subprocess.Popen(
            [sys.executable, "-u", "-m", "portal"], cwd=str(APP), env=env,
            stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT,
        )
        handle.close()

    def check(self) -> None:
        if self.process is None or self.process.poll() is None:
            return
        self.restarts += 1
        delay = min(60, 2 ** min(self.restarts, 6))
        say(f"player portal exited ({self.process.returncode}); restarting in {delay}s")
        self.process = None
        if not _stop_requested.wait(delay):
            self.start()

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(5)
            except subprocess.TimeoutExpired:
                self.process.kill()


PORTAL = PortalProcess()


def automatic_backup(label: str) -> None:
    if BACKUP_KEEP <= 0:
        return
    if launcher("backup", "create", label, check=False) not in (0, 1):
        say("automatic backup failed (the server keeps running)")
        return
    launcher("backup", "prune", "--keep", str(BACKUP_KEEP), check=False)


RESTART_REQUEST = RUNTIME / "restart-request"


def restart_due() -> bool:
    try:
        return float(RESTART_REQUEST.read_text(encoding="utf-8").strip() or 0) <= time.time()
    except (OSError, ValueError):
        return True


def apply_web_settings() -> None:
    """Settings saved in the portal (setup wizard / admin) win over compose defaults."""

    try:
        values = json.loads((APP / "data" / "portal-settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(values, dict):
        if values.get("public_host"):
            os.environ["NFS_PUBLIC_HOST"] = str(values["public_host"])
        if values.get("games"):
            os.environ["NFS_GAMES"] = ",".join(str(g) for g in values["games"])


def prepare_configuration() -> None:
    public_host = os.environ.get("NFS_PUBLIC_HOST", "").strip()
    games = os.environ.get("NFS_GAMES", "").strip()
    arguments = []
    if public_host:
        arguments += ["--public-host", public_host]
    if games and games != "all":
        arguments += ["--games", games]
    if arguments:
        say("applying " + " ".join(arguments).replace("--", ""))
        launcher("configure", *arguments)
    launcher("check")


def start_services() -> dict[str, int]:
    arguments = ["start", "--daemon"]
    games = os.environ.get("NFS_GAMES", "").strip()
    if games:
        arguments += ["--games", games]
    say("starting NFS Online Server")
    if launcher(*arguments, check=False) != 0:
        say("start failed")
        shutdown(1)
    expected = read_services()
    if not expected:
        say("no services were registered after start")
        shutdown(1)
    say("supervising: " + ", ".join(f"{n} (PID {p})" for n, p in expected.items()))
    return expected


def shutdown(exit_code: int) -> "None":
    _stop_requested.set()
    PORTAL.stop()
    if read_services():
        say("stopping services ...")
        launcher("stop", check=False)
    PID_FILE.unlink(missing_ok=True)
    raise SystemExit(exit_code)


def main() -> int:
    if "--healthcheck" in sys.argv[1:]:
        return healthcheck()

    os.chdir(APP)
    seed_volumes()
    # PIDs from a previous container are meaningless (and may collide).
    PID_FILE.unlink(missing_ok=True)

    os.environ["NFS_SUPERVISED"] = "1"
    apply_web_settings()
    prepare_configuration()

    busy = busy_ports()
    if busy:
        say("ERROR: these ports are already used by another program on this host:")
        for item in busy:
            say(f"  - {item}")
        say("Change the listed *_LISTEN / *_PUBLIC_PORT values in config/server.toml")
        say("(or stop the other program). Retrying in 60 seconds.")
        time.sleep(60)
        return 1

    offsets = {path: path.stat().st_size for path in LOGS.glob("*.log")}
    threading.Thread(target=follow_logs, args=(offsets,), daemon=True, name="logs").start()

    def on_signal(signum: int, _frame: object) -> None:
        say(f"received {signal.Signals(signum).name}")
        shutdown(0)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    automatic_backup("auto-start")
    expected = start_services()
    say("admin commands: docker exec -it <container> nfs --help")
    if portal_enabled():
        PORTAL.start()
        say("player portal started (" + os.environ.get("NFS_PORTAL_LISTEN", "0.0.0.0:20980") + ")")

    last_backup = time.monotonic()
    while not _stop_requested.wait(POLL_SECONDS):
        PORTAL.check()
        if RESTART_REQUEST.exists() and restart_due():
            RESTART_REQUEST.unlink(missing_ok=True)
            say("restart requested from the web portal")
            PORTAL.stop()
            launcher("stop", check=False)
            apply_web_settings()
            prepare_configuration()
            expected = start_services()
            if portal_enabled():
                PORTAL.start()
            continue
        if BACKUP_INTERVAL > 0 and time.monotonic() - last_backup >= BACKUP_INTERVAL:
            last_backup = time.monotonic()
            automatic_backup("auto-daily")
            rotate_logs()
        current = read_services()
        # The interactive console is not used in Docker, so the set of
        # services only changes when something dies.
        dead = [name for name, pid in expected.items() if current.get(name) != pid or not alive(pid)]
        if dead:
            say("service(s) stopped unexpectedly: " + ", ".join(dead) + " - restarting container")
            time.sleep(1.0)  # let the log thread flush the last lines
            shutdown(1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
