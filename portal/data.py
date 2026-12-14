"""Read-only access to accounts, rankings, sessions and Carbon progression.

The portal never writes game data. Every query opens its own read-only SQLite
connection, so it is safe to run next to the Classic and Carbon processes.
Account creation is the only write and goes through ``SQLiteAccountDatabase``.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

U2 = "underground2"
MW = "most_wanted"
CARBON = "carbon"

U2_CATEGORIES = (
    (0, "Circuit"),
    (1, "Sprint"),
    (2, "Drag"),
    (3, "Drift"),
    (4, "Street X"),
    (5, "URL"),
)
MW_CATEGORIES = (
    (0, "Gesamt"),
    (1, "Circuit"),
    (2, "Sprint"),
    (3, "Drag"),
)
CARBON_DEFAULT_SKILL = 1000.0


@dataclass(frozen=True)
class ClassicRow:
    position: int
    persona: str
    wins: int
    losses: int
    disconnects: int
    rep: int

    @property
    def races(self) -> int:
        return self.wins + self.losses + self.disconnects

    @property
    def win_rate(self) -> float:
        return (self.wins / self.races * 100.0) if self.races else 0.0


@dataclass(frozen=True)
class CarbonRow:
    position: int
    persona: str
    skill: float
    rep: float
    started: int
    finished: int
    dnf: int

    @property
    def finish_rate(self) -> float:
        return (self.finished / self.started * 100.0) if self.started else 0.0


@dataclass(frozen=True)
class OnlinePlayer:
    persona: str
    game: str
    since: float


@dataclass(frozen=True)
class RecentRace:
    game: str
    category: int
    track: str
    finished_at: float
    winner: str
    players: int


@contextmanager
def read_only(path: Path) -> Iterator[sqlite3.Connection | None]:
    if not path.is_file():
        yield None
        return
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout=5000")
        yield connection
    finally:
        connection.close()


def safe(default):
    """Decorator: a database error (locked, missing column...) yields *default*."""

    def wrap(function):
        def inner(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except sqlite3.Error:
                return default() if callable(default) else default
        inner.__name__ = function.__name__
        inner.__doc__ = function.__doc__
        return inner

    return wrap


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


_VISIBLE = """
      JOIN personas AS p ON p.persona_id = s.persona_id
      JOIN accounts AS a ON a.account_id = p.account_id
      LEFT JOIN blocked_emails AS b ON b.email_key = a.email_key
      LEFT JOIN game_leaderboard_visibility AS v
        ON v.persona_id = s.persona_id AND v.game = s.game
     WHERE a.enabled = 1 AND a.banned = 0 AND b.email_key IS NULL
       AND COALESCE(v.hidden, 0) = 0
"""


class PortalData:
    def __init__(self, account_db: Path, carbon_db: Path) -> None:
        self.account_db = account_db
        self.carbon_db = carbon_db

    # ------------------------------------------------------------------ #
    # Classic (U2 / MW)
    # ------------------------------------------------------------------ #
    @safe(list)
    def classic_leaderboard(
        self, game: str, category: int, *, limit: int = 100, persona: str | None = None
    ) -> list[ClassicRow]:
        with read_only(self.account_db) as connection:
            if connection is None or not _table_exists(connection, "game_player_stats"):
                return []
            rows = connection.execute(
                f"""
                SELECT p.display_name AS persona, s.wins, s.losses, s.disconnects, s.skill
                  FROM game_player_stats AS s
                  {_VISIBLE}
                   AND s.game = ? AND s.category = ?
                   AND (s.wins + s.losses + s.disconnects) > 0
                 ORDER BY s.skill DESC, s.wins DESC, s.losses ASC,
                          s.disconnects ASC, p.display_name_key ASC
                 LIMIT ?
                """,
                (game, int(category), int(limit) if persona is None else 100000),
            ).fetchall()
        result = [
            ClassicRow(index + 1, row["persona"], row["wins"], row["losses"],
                       row["disconnects"], row["skill"])
            for index, row in enumerate(rows)
        ]
        if persona is not None:
            key = persona.casefold()
            return [row for row in result if row.persona.casefold() == key]
        return result

    @safe(list)
    def recent_races(self, *, limit: int = 12) -> list[RecentRace]:
        races: list[RecentRace] = []
        with read_only(self.account_db) as connection:
            if connection is not None and _table_exists(connection, "game_races"):
                rows = connection.execute(
                    """
                    SELECT r.race_id, r.game, r.category, r.track, r.updated_at,
                           (SELECT p.display_name FROM game_race_results AS x
                              JOIN personas AS p ON p.persona_id = x.persona_id
                             WHERE x.race_id = r.race_id AND x.place > 0
                             ORDER BY x.place ASC LIMIT 1) AS winner,
                           (SELECT COUNT(*) FROM game_race_results AS x
                             WHERE x.race_id = r.race_id) AS players
                      FROM game_races AS r
                     ORDER BY r.updated_at DESC
                     LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()
                races.extend(
                    RecentRace(row["game"], row["category"], row["track"] or "",
                               float(row["updated_at"]), row["winner"] or "-",
                               int(row["players"]))
                    for row in rows
                )
        return races

    # ------------------------------------------------------------------ #
    # Carbon
    # ------------------------------------------------------------------ #
    @safe(list)
    def carbon_leaderboard(self, *, limit: int = 100) -> list[CarbonRow]:
        with read_only(self.carbon_db) as connection:
            if connection is None or not _table_exists(connection, "carbon_progression_accounts"):
                return []
            raw = connection.execute(
                """
                SELECT a.account_key, a.persona, s.stat, s.value
                  FROM carbon_progression_accounts AS a
                  LEFT JOIN carbon_progression_stats AS s ON s.account_key = a.account_key
                """
            ).fetchall()
        players: dict[str, dict[str, object]] = {}
        for row in raw:
            entry = players.setdefault(row["account_key"], {"persona": row["persona"]})
            if row["stat"] is not None and row["value"] is not None:
                entry[row["stat"]] = float(row["value"])
        hidden = self._hidden_accounts(CARBON)
        rows = []
        for key, entry in players.items():
            started = int(entry.get("Total_Online_Games_Started", 0) or 0)
            if started <= 0 or key in hidden:
                continue
            rows.append((
                str(entry["persona"]),
                float(entry.get("Skill_Level", CARBON_DEFAULT_SKILL)),
                float(entry.get("Online_Rep", 0.0)),
                started,
                int(entry.get("Total_Online_Games_Finished", 0) or 0),
                int(entry.get("DNF_Losses", 0) or 0),
            ))
        rows.sort(key=lambda r: (-r[1], -r[2], r[0].casefold()))
        return [CarbonRow(i + 1, *values) for i, values in enumerate(rows[:limit])]

    @safe(set)
    def _hidden_accounts(self, game: str) -> set[str]:
        """Account keys that must not appear on public boards (banned etc.)."""

        with read_only(self.account_db) as connection:
            if connection is None or not _table_exists(connection, "accounts"):
                return set()
            rows = connection.execute(
                """
                SELECT a.account_name_key FROM accounts AS a
                  LEFT JOIN blocked_emails AS b ON b.email_key = a.email_key
                 WHERE a.enabled = 0 OR a.banned = 1 OR b.email_key IS NOT NULL
                """
            ).fetchall()
        return {row[0] for row in rows}

    # ------------------------------------------------------------------ #
    # Accounts / sessions
    # ------------------------------------------------------------------ #
    @safe(list)
    def online_players(self) -> list[OnlinePlayer]:
        now = time.time()
        with read_only(self.account_db) as connection:
            if connection is None or not _table_exists(connection, "active_sessions"):
                return []
            rows = connection.execute(
                """
                SELECT p.display_name, s.game, s.connected_at
                  FROM active_sessions AS s
                  JOIN personas AS p ON p.persona_id = s.persona_id
                 WHERE s.expires_at > ?
                 ORDER BY s.connected_at ASC
                """,
                (now,),
            ).fetchall()
        return [OnlinePlayer(r[0], r[1], float(r[2])) for r in rows]

    @safe(0)
    def account_count(self) -> int:
        with read_only(self.account_db) as connection:
            if connection is None or not _table_exists(connection, "accounts"):
                return 0
            return int(connection.execute(
                "SELECT COUNT(*) FROM accounts WHERE enabled = 1 AND banned = 0"
            ).fetchone()[0])

    @safe(None)
    def persona_exists(self, persona: str) -> str | None:
        with read_only(self.account_db) as connection:
            if connection is None or not _table_exists(connection, "personas"):
                return None
            row = connection.execute(
                """
                SELECT p.display_name FROM personas AS p
                  JOIN accounts AS a ON a.account_id = p.account_id
                 WHERE p.display_name_key = ? AND a.enabled = 1 AND a.banned = 0
                """,
                (persona.strip().casefold(),),
            ).fetchone()
        return row[0] if row else None
