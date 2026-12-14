"""Editable in-game news for Underground 2 and Most Wanted.

The news text lives in ``data/news.json`` so that administrators can change it
at runtime (for example from the player portal) without restarting the game
services. The Classic web gateway reads the file on every news request; the
parsed content is cached by modification time.

File format::

    {"format": 1,
     "games": {"u2": {"text": "...", "updated": 1765700000, "author": "GOKU"},
               "mw": {"text": "...", "updated": ..., "author": ...}}}
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

GAMES = ("u2", "mw")
MAX_LENGTH = 2000
DEFAULT_TEXT = {
    "u2": "Need for Speed Underground 2 online services are available.",
    "mw": "Need for Speed Most Wanted online services are available.",
}
# The EA news document is a command header followed by plain text. ``%{`` /
# ``%}`` start and end commands, so they must never come from user input.
_COMMAND_MARKERS = re.compile(r"%\{|%\}")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


@dataclass(frozen=True)
class NewsEntry:
    game: str
    text: str
    updated: float
    author: str
    custom: bool


def sanitize(text: str) -> str:
    value = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    value = _COMMAND_MARKERS.sub("", value)
    value = _CONTROL.sub("", value)
    lines = [line.rstrip() for line in value.split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)[:MAX_LENGTH]


def encode_for_game(text: str) -> bytes:
    """The 2004/2005 clients render Windows-1252 (German umlauts included)."""

    return text.replace("\n", "\r\n").encode("cp1252", errors="replace")


def default_news_path() -> Path | None:
    explicit = os.environ.get("NFS_NEWS_FILE", "").strip()
    if explicit:
        return Path(explicit)
    root = os.environ.get("NFS_PACKAGE_ROOT", "").strip()
    return Path(root) / "data" / "news.json" if root else None


class NewsStore:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._cache: tuple[int, dict] | None = None

    def _load(self) -> dict:
        if self.path is None:
            return {}
        try:
            stamp = self.path.stat().st_mtime_ns
        except OSError:
            return {}
        with self._lock:
            if self._cache and self._cache[0] == stamp:
                return self._cache[1]
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
                games = payload.get("games", {}) if isinstance(payload, dict) else {}
                if not isinstance(games, dict):
                    games = {}
            except (OSError, ValueError):
                games = {}
            self._cache = (stamp, games)
            return games

    def get(self, game: str) -> NewsEntry:
        entry = self._load().get(game)
        if isinstance(entry, dict) and str(entry.get("text", "")).strip():
            return NewsEntry(game, sanitize(entry["text"]), float(entry.get("updated", 0) or 0),
                             str(entry.get("author", "")), True)
        return NewsEntry(game, DEFAULT_TEXT.get(game, ""), 0.0, "", False)

    def all(self) -> dict[str, NewsEntry]:
        return {game: self.get(game) for game in GAMES}

    def set(self, game: str, text: str, *, author: str = "") -> NewsEntry:
        if game not in GAMES:
            raise ValueError(f"unknown game: {game}")
        if self.path is None:
            raise ValueError("no news file configured")
        clean = sanitize(text)
        with self._lock:
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(payload, dict) or not isinstance(payload.get("games"), dict):
                    raise ValueError
            except (OSError, ValueError):
                payload = {"format": 1, "games": {}}
            if clean:
                payload["games"][game] = {"text": clean, "updated": time.time(), "author": author}
            else:
                payload["games"].pop(game, None)  # empty = back to the default text
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, self.path)
            self._cache = None
        return self.get(game)
