"""SQLite record of what has been synced, so the next run only handles the difference."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from .client import Album, Track

SCHEMA = """
CREATE TABLE IF NOT EXISTS albums (
    album_id     INTEGER PRIMARY KEY,
    title        TEXT NOT NULL,
    artist       TEXT NOT NULL,
    num_tracks   INTEGER NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('synced', 'unavailable')),
    saved_at     TEXT,  -- when you saved the album on TIDAL
    checked_at   TEXT NOT NULL
);

-- Track list of each album as last seen, so a changed album only yields its new tracks.
CREATE TABLE IF NOT EXISTS album_tracks (
    album_id  INTEGER NOT NULL REFERENCES albums(album_id) ON DELETE CASCADE,
    track_id  INTEGER NOT NULL,
    title     TEXT NOT NULL,
    isrc      TEXT,
    PRIMARY KEY (album_id, track_id)
);

-- Every track this tool saved to your collection. When the album is unsaved and the
-- tool unsaves the track again, removed_at/removed_run_id are filled in; the row stays
-- as history.
CREATE TABLE IF NOT EXISTS added_tracks (
    track_id        INTEGER NOT NULL,
    album_id        INTEGER NOT NULL,
    title           TEXT NOT NULL,
    run_id          INTEGER NOT NULL REFERENCES runs(run_id),
    added_at        TEXT NOT NULL,
    removed_run_id  INTEGER REFERENCES runs(run_id),
    removed_at      TEXT,
    -- Date added on TIDAL: 0 = when the sync saved it, 1 = the album's date added,
    -- -1 = being saved again with the album's date (unfinished if a run stopped).
    date_set        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (track_id, run_id)
);

CREATE TABLE IF NOT EXISTS runs (
    run_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    mode            TEXT NOT NULL,
    dry_run         INTEGER NOT NULL,
    albums_total    INTEGER,
    albums_checked  INTEGER,
    albums_removed  INTEGER,
    tracks_added    INTEGER,
    tracks_removed  INTEGER,
    error           TEXT
);
"""

SCHEMA += """
-- What dedupe unsaved, with the original date added, so `dedupe --undo` can restore it.
CREATE TABLE IF NOT EXISTS dedupe_log (
    run_id       INTEGER NOT NULL REFERENCES runs(run_id),
    kind         TEXT NOT NULL CHECK (kind IN ('track', 'album')),
    item_id      INTEGER NOT NULL,
    title        TEXT NOT NULL,
    album_id     INTEGER,
    album_title  TEXT,
    added_at     TEXT,
    kept_id      INTEGER,  -- for a track: the copy that was kept
    reason       TEXT NOT NULL,
    logged_at    TEXT NOT NULL,
    undone_at    TEXT,
    PRIMARY KEY (run_id, kind, item_id)
);
"""

SCHEMA += """
CREATE TABLE IF NOT EXISTS meta (
    key    TEXT PRIMARY KEY,
    value  TEXT
);

-- Tracks the shuffle playlist used in the current round (see shuffle.py).
CREATE TABLE IF NOT EXISTS shuffle_picked (
    track_id   INTEGER PRIMARY KEY,
    picked_at  TEXT NOT NULL
);
"""

# Columns added after the first release, for databases created before them.
MIGRATIONS = [
    ("added_tracks", "removed_run_id", "INTEGER REFERENCES runs(run_id)"),
    ("added_tracks", "removed_at", "TEXT"),
    ("runs", "tracks_removed", "INTEGER"),
    ("albums", "saved_at", "TEXT"),
    ("added_tracks", "date_set", "INTEGER NOT NULL DEFAULT 0"),
]


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class State:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        for table, column, decl in MIGRATIONS:
            columns = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if column not in columns:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    def close(self) -> None:
        self.db.close()

    # --- albums -----------------------------------------------------------------

    def known_albums(self) -> dict[int, sqlite3.Row]:
        rows = self.db.execute("SELECT * FROM albums").fetchall()
        return {r["album_id"]: r for r in rows}

    def album_track_ids(self, album_id: int) -> set[int]:
        rows = self.db.execute(
            "SELECT track_id FROM album_tracks WHERE album_id = ?", (album_id,)
        ).fetchall()
        return {r["track_id"] for r in rows}

    def album(self, album_id: int) -> Album:
        r = self.db.execute("SELECT * FROM albums WHERE album_id = ?", (album_id,)).fetchone()
        return Album(
            id=r["album_id"], title=r["title"], artist=r["artist"], num_tracks=r["num_tracks"]
        )

    def active_added_tracks(self, album_id: int) -> list[Track]:
        """Tracks this tool saved for the album and has not unsaved since."""
        rows = self.db.execute(
            """SELECT track_id, MIN(title) AS title FROM added_tracks
               WHERE album_id = ? AND removed_at IS NULL GROUP BY track_id ORDER BY track_id""",
            (album_id,),
        ).fetchall()
        return [Track(id=r["track_id"], title=r["title"], isrc=None) for r in rows]

    def forget_album(self, album_id: int, removed_track_ids: Iterable[int], run_id: int) -> None:
        """Drop an unsaved album and mark the tracks the tool unsaved for it."""
        ts = now()
        with self.db:
            self.db.executemany(
                """UPDATE added_tracks SET removed_at = ?, removed_run_id = ?
                   WHERE album_id = ? AND track_id = ? AND removed_at IS NULL""",
                [(ts, run_id, album_id, t) for t in removed_track_ids],
            )
            self.db.execute("DELETE FROM albums WHERE album_id = ?", (album_id,))

    def record_album(
        self,
        album: Album,
        status: str,
        tracks: list[Track],
        added: list[Track],
        run_id: int,
    ) -> None:
        """Store an album's outcome in one transaction, so an interrupted run resumes cleanly."""
        ts = now()
        with self.db:
            self.db.execute(
                """INSERT INTO albums
                     (album_id, title, artist, num_tracks, status, checked_at, saved_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (album_id) DO UPDATE SET
                     title = excluded.title, artist = excluded.artist,
                     num_tracks = excluded.num_tracks, status = excluded.status,
                     checked_at = excluded.checked_at,
                     saved_at = COALESCE(excluded.saved_at, albums.saved_at)""",
                (album.id, album.title, album.artist, album.num_tracks, status, ts, album.added_at),
            )
            self.db.execute("DELETE FROM album_tracks WHERE album_id = ?", (album.id,))
            self.db.executemany(
                "INSERT OR IGNORE INTO album_tracks VALUES (?, ?, ?, ?)",
                [(album.id, t.id, t.title, t.isrc) for t in tracks],
            )
            self.db.executemany(
                "INSERT OR IGNORE INTO added_tracks "
                "(track_id, album_id, title, run_id, added_at, date_set) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (t.id, album.id, t.title, run_id, ts, int(album.added_at is not None))
                    for t in added
                ],
            )

    # --- runs -------------------------------------------------------------------

    def undated_tracks(self) -> dict[int, list[tuple[int, bool]]]:
        """Sync-added tracks still saved with the sync's date instead of the album's.

        Returns {album_id: [(track_id, unfinished), ...]} for albums that are still synced.
        """
        rows = self.db.execute(
            """SELECT t.album_id, t.track_id, MIN(t.date_set) AS date_set
               FROM added_tracks t JOIN albums a ON a.album_id = t.album_id
               WHERE t.removed_at IS NULL AND a.status = 'synced'
               GROUP BY t.album_id, t.track_id
               HAVING MAX(t.date_set) < 1
               ORDER BY t.album_id, t.track_id"""
        ).fetchall()
        out: dict[int, list[tuple[int, bool]]] = {}
        for r in rows:
            out.setdefault(r["album_id"], []).append((r["track_id"], r["date_set"] == -1))
        return out

    def set_date_state(self, album_id: int, track_ids: Iterable[int], value: int) -> None:
        with self.db:
            self.db.executemany(
                """UPDATE added_tracks SET date_set = ?
                   WHERE album_id = ? AND track_id = ? AND removed_at IS NULL""",
                [(value, album_id, t) for t in track_ids],
            )

    # --- meta and shuffle --------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        r = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return r["value"] if r else None

    def set_meta(self, key: str, value: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def shuffle_picked(self) -> set[int]:
        return {r["track_id"] for r in self.db.execute("SELECT track_id FROM shuffle_picked")}

    def reset_shuffle(self) -> None:
        with self.db:
            self.db.execute("DELETE FROM shuffle_picked")

    def record_shuffle_picks(self, track_ids: Iterable[int]) -> None:
        ts = now()
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO shuffle_picked (track_id, picked_at) VALUES (?, ?)",
                [(t, ts) for t in track_ids],
            )

    # --- dedupe -----------------------------------------------------------------

    def unavailable_album_ids(self) -> set[int]:
        rows = self.db.execute("SELECT album_id FROM albums WHERE status = 'unavailable'")
        return {r["album_id"] for r in rows}

    def log_dedupe(
        self,
        run_id: int,
        kind: str,
        item_id: int,
        title: str,
        album_id: int | None,
        album_title: str | None,
        added_at: str | None,
        kept_id: int | None,
        reason: str,
    ) -> None:
        with self.db:
            self.db.execute(
                """INSERT OR REPLACE INTO dedupe_log (run_id, kind, item_id, title, album_id,
                     album_title, added_at, kept_id, reason, logged_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    kind,
                    item_id,
                    title,
                    album_id,
                    album_title,
                    added_at,
                    kept_id,
                    reason,
                    now(),
                ),
            )

    def last_dedupe_run(self) -> int | None:
        r = self.db.execute("SELECT MAX(run_id) FROM dedupe_log WHERE undone_at IS NULL").fetchone()
        return r[0]

    def dedupe_log(self, run_id: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM dedupe_log WHERE run_id = ? AND undone_at IS NULL", (run_id,)
        ).fetchall()

    def mark_dedupe_undone(self, run_id: int) -> None:
        with self.db:
            self.db.execute(
                "UPDATE dedupe_log SET undone_at = ? WHERE run_id = ? AND undone_at IS NULL",
                (now(), run_id),
            )

    def start_run(self, mode: str, dry_run: bool) -> int:
        with self.db:
            cur = self.db.execute(
                "INSERT INTO runs (started_at, mode, dry_run) VALUES (?, ?, ?)",
                (now(), mode, int(dry_run)),
            )
        return int(cur.lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        albums_total: int = 0,
        albums_checked: int = 0,
        albums_removed: int = 0,
        tracks_added: int = 0,
        tracks_removed: int = 0,
        error: str | None = None,
    ) -> None:
        with self.db:
            self.db.execute(
                """UPDATE runs SET finished_at = ?, albums_total = ?, albums_checked = ?,
                   albums_removed = ?, tracks_added = ?, tracks_removed = ?, error = ?
                   WHERE run_id = ?""",
                (
                    now(),
                    albums_total,
                    albums_checked,
                    albums_removed,
                    tracks_added,
                    tracks_removed,
                    error,
                    run_id,
                ),
            )

    # --- reporting --------------------------------------------------------------

    def summary(self) -> dict:
        q = self.db.execute
        return {
            "albums_synced": q("SELECT COUNT(*) FROM albums WHERE status='synced'").fetchone()[0],
            "albums_unavailable": q(
                "SELECT COUNT(*) FROM albums WHERE status='unavailable'"
            ).fetchone()[0],
            "tracks_saved_by_tool": q(
                "SELECT COUNT(DISTINCT track_id) FROM added_tracks WHERE removed_at IS NULL"
            ).fetchone()[0],
            "tracks_unsaved_by_tool": q(
                "SELECT COUNT(DISTINCT track_id) FROM added_tracks WHERE removed_at IS NOT NULL"
            ).fetchone()[0],
            "recent_runs": [
                dict(r) for r in q("SELECT * FROM runs ORDER BY run_id DESC LIMIT 5").fetchall()
            ],
        }
