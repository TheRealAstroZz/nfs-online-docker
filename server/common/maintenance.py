"""Backups, restores and integrity checks for the persistent server data.

Backups are ZIP files under ``data/backups``. SQLite databases are copied with
SQLite's online backup API, so a backup can be taken while the server runs and
is always internally consistent. Every archive carries a ``manifest.json``
with SHA-256 checksums and the integrity-check result at backup time.

A restore replaces the contents of ``data/`` (except ``data/backups``) with
the archive. It must not happen under running services, so when the server is
running the archive is *staged* and applied automatically by the next start.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

MANIFEST = "manifest.json"
PENDING_NAME = ".restore-pending.zip"
SKIP_SUFFIXES = (".lock", ".tmp", "-wal", "-shm", "-journal")
SQLITE_SUFFIXES = (".sqlite3", ".sqlite", ".db")
AUTO_PREFIX = "auto-"


class MaintenanceError(RuntimeError):
    """User-facing maintenance failure."""


@dataclass(frozen=True)
class BackupInfo:
    path: Path
    created: float
    label: str
    size: int
    files: int


@dataclass(frozen=True)
class CheckResult:
    path: Path
    ok: bool
    details: tuple[str, ...]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _is_sqlite(path: Path) -> bool:
    if path.suffix.lower() not in SQLITE_SUFFIXES:
        return False
    try:
        with path.open("rb") as handle:
            return handle.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def _data_files(data_root: Path) -> Iterable[Path]:
    backups = data_root / "backups"
    for path in sorted(data_root.rglob("*")):
        if not path.is_file() or backups in path.parents:
            continue
        if path.name.endswith(SKIP_SUFFIXES):
            continue
        yield path


def _clean_label(label: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in label.strip())
    return cleaned.strip("-")[:40]


# --------------------------------------------------------------------------- #
# integrity
# --------------------------------------------------------------------------- #

def check_sqlite(path: Path) -> CheckResult:
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error as exc:
        return CheckResult(path, False, (f"cannot open: {exc}",))
    try:
        connection.execute("PRAGMA busy_timeout=10000")
        problems = [row[0] for row in connection.execute("PRAGMA integrity_check")]
        details: list[str] = []
        if problems != ["ok"]:
            details.extend(str(item) for item in problems[:20])
        foreign = connection.execute("PRAGMA foreign_key_check").fetchall()
        for table, rowid, parent, _ in foreign[:20]:
            details.append(f"foreign key: {table} row {rowid} references missing {parent}")
        if len(foreign) > 20:
            details.append(f"... and {len(foreign) - 20} more foreign key problems")
        return CheckResult(path, not details, tuple(details))
    except sqlite3.Error as exc:
        return CheckResult(path, False, (f"check failed: {exc}",))
    finally:
        connection.close()


def check_json(path: Path) -> CheckResult:
    try:
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".jsonl":
            for number, line in enumerate(text.splitlines(), 1):
                if line.strip():
                    json.loads(line)
        else:
            json.loads(text)
    except (OSError, ValueError) as exc:
        return CheckResult(path, False, (str(exc),))
    return CheckResult(path, True, ())


def check_data(data_root: Path, extra: Iterable[Path] = ()) -> list[CheckResult]:
    results: list[CheckResult] = []
    seen: set[Path] = set()
    for path in [*_data_files(data_root), *extra]:
        resolved = path.resolve()
        if resolved in seen or not path.is_file():
            continue
        seen.add(resolved)
        if _is_sqlite(path):
            results.append(check_sqlite(path))
        elif path.suffix in (".json", ".jsonl"):
            results.append(check_json(path))
    return results


# --------------------------------------------------------------------------- #
# backup
# --------------------------------------------------------------------------- #

def create_backup(
    package_root: Path,
    data_root: Path,
    *,
    label: str = "manual",
    config_file: Path | None = None,
    extra_databases: Iterable[Path] = (),
    version: str = "",
    keep_auto: int | None = None,
) -> BackupInfo:
    backups = data_root / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    clean = _clean_label(label) or "manual"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = backups / f"nfs-backup-{stamp}-{clean}.zip"
    counter = 1
    while target.exists():
        counter += 1
        target = backups / f"nfs-backup-{stamp}-{clean}-{counter}.zip"

    entries: list[dict[str, object]] = []
    checks: list[dict[str, object]] = []
    sources: list[Path] = list(_data_files(data_root))
    for extra in extra_databases:
        if extra.is_file() and extra.resolve() not in {p.resolve() for p in sources}:
            sources.append(extra)

    with tempfile.TemporaryDirectory(prefix="nfs-backup-") as scratch:
        scratch_root = Path(scratch)
        partial = target.with_suffix(".zip.partial")
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as archive:
            for source in sources:
                try:
                    relative = source.resolve().relative_to(package_root.resolve()).as_posix()
                except ValueError:
                    relative = "external/" + source.name
                payload = source
                if _is_sqlite(source):
                    copy = scratch_root / (str(len(entries)) + source.suffix)
                    _sqlite_snapshot(source, copy)
                    result = check_sqlite(copy)
                    checks.append({"file": relative, "ok": result.ok, "details": list(result.details)})
                    payload = copy
                archive.write(payload, "files/" + relative)
                entries.append({"file": relative, "sha256": _sha256(payload), "size": payload.stat().st_size})
            if config_file is not None and config_file.is_file():
                relative = config_file.resolve().relative_to(package_root.resolve()).as_posix()
                archive.write(config_file, "files/" + relative)
                entries.append({"file": relative, "sha256": _sha256(config_file),
                                "size": config_file.stat().st_size, "config": True})
            manifest = {
                "format": 1,
                "created": time.time(),
                "label": clean,
                "version": version,
                "files": entries,
                "integrity": checks,
            }
            archive.writestr(MANIFEST, json.dumps(manifest, indent=2))
        os.replace(partial, target)

    if keep_auto is not None and clean.startswith(AUTO_PREFIX.rstrip("-")):
        prune_auto_backups(data_root, keep_auto)
    return _info(target)


def _sqlite_snapshot(source: Path, destination: Path) -> None:
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    try:
        dst = sqlite3.connect(destination)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _info(path: Path) -> BackupInfo:
    created, label, files = path.stat().st_mtime, "", 0
    try:
        with zipfile.ZipFile(path) as archive:
            manifest = json.loads(archive.read(MANIFEST))
        created = float(manifest.get("created", created))
        label = str(manifest.get("label", ""))
        files = len(manifest.get("files", []))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        label = "(damaged)"
    return BackupInfo(path, created, label, path.stat().st_size, files)


def list_backups(data_root: Path) -> list[BackupInfo]:
    backups = data_root / "backups"
    if not backups.is_dir():
        return []
    return sorted((_info(path) for path in backups.glob("nfs-backup-*.zip")),
                  key=lambda item: item.created, reverse=True)


def prune_auto_backups(data_root: Path, keep: int) -> list[Path]:
    automatic = [item for item in list_backups(data_root) if item.label.startswith(AUTO_PREFIX.rstrip("-"))]
    removed = []
    for item in automatic[max(0, keep):]:
        item.path.unlink(missing_ok=True)
        removed.append(item.path)
    return removed


def resolve_backup(data_root: Path, name: str) -> Path:
    candidate = Path(name)
    if candidate.is_file():
        return candidate
    if not name.isdigit():
        matches = [item for item in list_backups(data_root)
                   if item.path.name == name or name in item.path.name or item.label == name]
        if matches:
            return matches[0].path  # newest match
    if name.isdigit():
        backups = list_backups(data_root)
        index = int(name) - 1
        if 0 <= index < len(backups):
            return backups[index].path
    raise MaintenanceError(f"backup not found: {name} (see 'backup list')")


def verify_backup(path: Path) -> dict[str, object]:
    try:
        with zipfile.ZipFile(path) as archive:
            manifest = json.loads(archive.read(MANIFEST))
            for entry in manifest.get("files", []):
                data = archive.read("files/" + entry["file"])
                if hashlib.sha256(data).hexdigest() != entry["sha256"]:
                    raise MaintenanceError(f"{path.name}: checksum mismatch for {entry['file']}")
    except (KeyError, ValueError, zipfile.BadZipFile) as exc:
        raise MaintenanceError(f"{path.name} is not a valid backup: {exc}") from exc
    return manifest


# --------------------------------------------------------------------------- #
# restore
# --------------------------------------------------------------------------- #

def stage_restore(data_root: Path, backup: Path) -> Path:
    verify_backup(backup)
    pending = data_root / "backups" / PENDING_NAME
    shutil.copy2(backup, pending)
    return pending


def pending_restore(data_root: Path) -> Path | None:
    pending = data_root / "backups" / PENDING_NAME
    return pending if pending.is_file() else None


def restore_backup(
    package_root: Path,
    data_root: Path,
    backup: Path,
    *,
    include_config: bool = False,
    safety_backup: bool = True,
    version: str = "",
) -> BackupInfo | None:
    """Replace data/ with the archive. The caller must ensure services are stopped."""

    manifest = verify_backup(backup)
    safety = None
    if safety_backup:
        safety = create_backup(package_root, data_root, label="before-restore", version=version)
    data_prefix = data_root.resolve().relative_to(package_root.resolve()).as_posix() + "/"
    with tempfile.TemporaryDirectory(prefix="nfs-restore-", dir=str(data_root)) as scratch:
        scratch_root = Path(scratch)
        with zipfile.ZipFile(backup) as archive:
            archive.extractall(scratch_root)
        files = scratch_root / "files"
        # Remove current data except backups and the scratch directory.
        for item in data_root.iterdir():
            if item.name == "backups" or item.resolve() == scratch_root.resolve():
                continue
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()
        for entry in manifest.get("files", []):
            relative = str(entry["file"])
            source = files / relative
            if entry.get("config"):
                if not include_config:
                    continue
                destination = package_root / relative
            elif relative.startswith(data_prefix):
                destination = package_root / relative
            else:
                continue  # external database outside data/: not restored automatically
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    for name in ("users", "classic", "carbon", "backups"):
        (data_root / name).mkdir(parents=True, exist_ok=True)
    return safety
