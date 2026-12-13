"""One-way sync: every track on a saved album ends up in your saved tracks.

Saved tracks that are not on any saved album are left alone, and no album is ever
saved because of a track.

Which albums are looked at:

* incremental (default): albums saved since the last run, plus albums whose track
  count changed on TIDAL (only their *new* tracks are considered). Already synced
  albums are not re-checked, so a track you unsaved on purpose stays unsaved.
* full (``--full``): every saved album, every track. Re-saves tracks you removed.

A track counts as already saved if its TIDAL id is in your saved tracks, or (unless
``match_isrc`` is off) a saved track has the same ISRC, i.e. the same recording from
another release such as the single.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from .client import Album, AlbumNotFound, LibraryClient, Track
from .state import State

log = logging.getLogger(__name__)


@dataclass
class AlbumResult:
    album: Album
    added: list[Track] = field(default_factory=list)
    unavailable: bool = False


@dataclass
class SyncReport:
    albums_total: int = 0
    albums_removed: int = 0
    albums: list[AlbumResult] = field(default_factory=list)

    @property
    def tracks_added(self) -> int:
        return sum(len(r.added) for r in self.albums)


def plan_albums(
    favorites: list[Album], state: State, full: bool
) -> tuple[list[tuple[Album, set[int] | None]], set[int]]:
    """Return (albums to check, album ids to forget).

    Each album to check comes with the track ids already seen on it (``None`` means
    consider every track).
    """
    known = state.known_albums()
    current_ids = {a.id for a in favorites}
    removed = set(known) - current_ids

    todo: list[tuple[Album, set[int] | None]] = []
    for album in favorites:
        prev = known.get(album.id)
        if full or prev is None:
            todo.append((album, None))
        elif prev["status"] == "synced" and prev["num_tracks"] != album.num_tracks:
            todo.append((album, state.album_track_ids(album.id)))
    return todo, removed


def run_sync(
    client: LibraryClient,
    state: State,
    *,
    full: bool = False,
    dry_run: bool = False,
    match_isrc: bool = True,
    progress: Callable[[str], None] = lambda _msg: None,
) -> SyncReport:
    run_id = state.start_run("full" if full else "incremental", dry_run)
    report = SyncReport()
    try:
        favorites = client.favorite_albums()
        report.albums_total = len(favorites)
        todo, removed = plan_albums(favorites, state, full)
        report.albums_removed = len(removed)
        if removed and not dry_run:
            state.forget_albums(removed)

        progress(
            f"{len(favorites)} saved albums: {len(todo)} to check, {len(removed)} no longer saved."
        )
        if todo:
            _sync_albums(client, state, todo, report, run_id, dry_run, match_isrc, progress)
    except BaseException as e:
        state.finish_run(
            run_id,
            albums_total=report.albums_total,
            albums_checked=len(report.albums),
            albums_removed=report.albums_removed,
            tracks_added=report.tracks_added,
            error=f"{type(e).__name__}: {e}",
        )
        raise
    state.finish_run(
        run_id,
        albums_total=report.albums_total,
        albums_checked=len(report.albums),
        albums_removed=report.albums_removed,
        tracks_added=report.tracks_added,
    )
    return report


def _sync_albums(
    client: LibraryClient,
    state: State,
    todo: list[tuple[Album, set[int] | None]],
    report: SyncReport,
    run_id: int,
    dry_run: bool,
    match_isrc: bool,
    progress: Callable[[str], None],
) -> None:
    # Only needed when there is work to do, which keeps a no-change run to a few requests.
    saved = client.favorite_tracks()
    saved_ids = {t.id for t in saved}
    saved_isrcs = {t.isrc for t in saved if t.isrc} if match_isrc else set()

    for i, (album, seen) in enumerate(todo, 1):
        label = f"[{i}/{len(todo)}] {album.artist} - {album.title}"
        try:
            tracks = client.album_tracks(album.id)
        except AlbumNotFound:
            progress(f"{label}: not available on TIDAL any more, skipped")
            report.albums.append(AlbumResult(album, unavailable=True))
            if not dry_run:
                state.record_album(album, "unavailable", [], [], run_id)
            continue

        missing: list[Track] = []
        for t in tracks:
            if seen is not None and t.id in seen:
                continue
            if t.id in saved_ids or (t.isrc and t.isrc in saved_isrcs):
                continue
            if any(m.id == t.id for m in missing):
                continue
            missing.append(t)

        if missing and not dry_run:
            client.add_favorite_tracks([t.id for t in missing])
        if not dry_run:
            state.record_album(album, "synced", tracks, missing, run_id)
        # Count them as saved for the rest of this run, so a recording on two albums
        # is only added once.
        saved_ids.update(t.id for t in missing)
        if match_isrc:
            saved_isrcs.update(t.isrc for t in missing if t.isrc)

        report.albums.append(AlbumResult(album, added=missing))
        verb = "would add" if dry_run else "added"
        progress(f"{label}: {verb} {len(missing)} of {len(tracks)} tracks")
