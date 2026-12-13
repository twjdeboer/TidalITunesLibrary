"""Keep saved tracks in step with saved albums.

* Saving an album saves all its tracks.
* Unsaving an album unsaves the tracks this tool saved for it. Tracks of that album
  you had already saved yourself before the sync stay saved.
* Saved tracks that are not on any saved album are left alone, and no album is ever
  saved because of a track.

Tracks are saved with the album's date added, so they sort next to the album in your
collection. ``run_backdate`` gives tracks saved before that existed the same date.

Tracks are matched by TIDAL track id. The same song on two albums has two ids, so it
is saved once per album.

Which albums are looked at:

* incremental (default): albums saved since the last run, plus albums whose track
  count changed on TIDAL (only their *new* tracks are considered). Already synced
  albums are not re-checked, so a track you unsaved on purpose stays unsaved.
* full (``--full``): every saved album, every track. Re-saves tracks you removed.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .client import Album, AlbumNotFound, LibraryClient, Track
from .state import State

log = logging.getLogger(__name__)

# Unsaving this many albums in one run is more likely a TIDAL hiccup than intent.
MASS_REMOVAL_LIMIT = 10


class MassRemovalRefused(Exception):
    pass


@dataclass
class AlbumResult:
    album: Album
    added: list[Track] = field(default_factory=list)
    unavailable: bool = False


@dataclass
class RemovedAlbum:
    album: Album
    removed: list[Track] = field(default_factory=list)
    kept: int = 0  # tracks of this album you had saved yourself


@dataclass
class SyncReport:
    albums_total: int = 0
    albums: list[AlbumResult] = field(default_factory=list)
    removed: list[RemovedAlbum] = field(default_factory=list)

    @property
    def tracks_added(self) -> int:
        return sum(len(r.added) for r in self.albums)

    @property
    def tracks_removed(self) -> int:
        return sum(len(r.removed) for r in self.removed)


def plan_albums(
    favorites: list[Album], state: State, full: bool
) -> tuple[list[tuple[Album, set[int] | None]], list[Album]]:
    """Return (albums to check, albums no longer saved).

    Each album to check comes with the track ids already seen on it (``None`` means
    consider every track).
    """
    known = state.known_albums()
    current_ids = {a.id for a in favorites}
    removed = [state.album(album_id) for album_id in known if album_id not in current_ids]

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
    allow_mass_removal: bool = False,
    progress: Callable[[str], None] = lambda _msg: None,
) -> SyncReport:
    run_id = state.start_run("full" if full else "incremental", dry_run)
    report = SyncReport()
    try:
        favorites = client.favorite_albums()
        report.albums_total = len(favorites)
        todo, removed = plan_albums(favorites, state, full)
        progress(
            f"{len(favorites)} saved albums: {len(todo)} to check, {len(removed)} no longer saved."
        )
        if len(removed) > MASS_REMOVAL_LIMIT and not (allow_mass_removal or dry_run):
            raise MassRemovalRefused(
                f"{len(removed)} albums are no longer saved, so their tracks would be unsaved. "
                f"Check with --dry-run, then rerun with --allow-mass-removal if that is right."
            )

        if todo or removed:
            # Only fetched when there is work, which keeps a no-change run to a few requests.
            saved_ids = {t.id for t in client.favorite_tracks()}
            _remove_albums(client, state, removed, saved_ids, report, run_id, dry_run, progress)
            _sync_albums(client, state, todo, saved_ids, report, run_id, dry_run, progress)
    except BaseException as e:
        _finish(state, run_id, report, error=f"{type(e).__name__}: {e}")
        raise
    _finish(state, run_id, report)
    return report


def _finish(state: State, run_id: int, report: SyncReport, error: str | None = None) -> None:
    state.finish_run(
        run_id,
        albums_total=report.albums_total,
        albums_checked=len(report.albums),
        albums_removed=len(report.removed),
        tracks_added=report.tracks_added,
        tracks_removed=report.tracks_removed,
        error=error,
    )


def _remove_albums(
    client: LibraryClient,
    state: State,
    removed: list[Album],
    saved_ids: set[int],
    report: SyncReport,
    run_id: int,
    dry_run: bool,
    progress: Callable[[str], None],
) -> None:
    for i, album in enumerate(removed, 1):
        label = f"[unsaved {i}/{len(removed)}] {album.artist} - {album.title}"
        ours = state.active_added_tracks(album.id)
        ours_ids = {t.id for t in ours}
        # Ones you unsaved by hand already are gone; nothing to do for those.
        to_remove = [t for t in ours if t.id in saved_ids]
        kept = len((state.album_track_ids(album.id) & saved_ids) - ours_ids)

        if not dry_run:
            for t in to_remove:
                client.remove_favorite_track(t.id)
            # One transaction after the removals: if the run stops half way, the album
            # is still in the state and the next run finishes the job.
            state.forget_album(album.id, ours_ids, run_id)
        saved_ids.difference_update(t.id for t in to_remove)

        report.removed.append(RemovedAlbum(album, removed=to_remove, kept=kept))
        verb = "would remove" if dry_run else "removed"
        extra = f", kept {kept} you saved yourself" if kept else ""
        progress(f"{label}: {verb} {len(to_remove)} tracks{extra}")


def _sync_albums(
    client: LibraryClient,
    state: State,
    todo: list[tuple[Album, set[int] | None]],
    saved_ids: set[int],
    report: SyncReport,
    run_id: int,
    dry_run: bool,
    progress: Callable[[str], None],
) -> None:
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
            if t.id in saved_ids or any(m.id == t.id for m in missing):
                continue
            missing.append(t)

        if missing and not dry_run:
            client.add_favorite_tracks([t.id for t in missing], album.added_at)
        if not dry_run:
            state.record_album(album, "synced", tracks, missing, run_id)
        saved_ids.update(t.id for t in missing)

        report.albums.append(AlbumResult(album, added=missing))
        verb = "would add" if dry_run else "added"
        progress(f"{label}: {verb} {len(missing)} of {len(tracks)} tracks")


@dataclass
class BackdateReport:
    albums: int = 0
    tracks: int = 0
    skipped_unsaved: int = 0  # tracks you unsaved by hand since the sync added them


def run_backdate(
    client: LibraryClient,
    state: State,
    *,
    dry_run: bool = False,
    pause: float = 0.0,
    progress: Callable[[str], None] = lambda _msg: None,
) -> BackdateReport:
    """Give tracks the sync added the date you saved their album, instead of the sync's.

    TIDAL only takes a date when a track is saved, so each track is unsaved and saved
    again. Before that, the tracks are marked unfinished in the state; if the run stops
    half way, the next run saves them again even if they are missing from your tracks.
    """
    run_id = state.start_run("backdate", dry_run)
    report = BackdateReport()
    try:
        todo = state.undated_tracks()
        if not todo:
            progress("All tracks added by the sync already have their album's date.")
        else:
            albums = {a.id: a for a in client.favorite_albums()}
            saved_ids = {t.id for t in client.favorite_tracks()}
            for i, (album_id, rows) in enumerate(todo.items(), 1):
                album = albums.get(album_id)
                if album is None or not album.added_at:
                    continue  # unsaved since the last sync; the next sync removes its tracks
                ids = [t for t, unfinished in rows if unfinished or t in saved_ids]
                report.skipped_unsaved += len(rows) - len(ids)
                if not ids:
                    continue
                verb = "would date" if dry_run else "dated"
                if not dry_run:
                    state.set_date_state(album_id, ids, -1)
                    client.readd_favorite_tracks(ids, album.added_at)
                    state.set_date_state(album_id, ids, 1)
                    time.sleep(pause)  # be gentle: TIDAL penalises bursts of writes
                report.albums += 1
                report.tracks += len(ids)
                progress(
                    f"[{i}/{len(todo)}] {album.artist} - {album.title}: "
                    f"{verb} {len(ids)} tracks {album.added_at[:10]}"
                )
    except BaseException as e:
        state.finish_run(
            run_id,
            albums_checked=report.albums,
            tracks_added=report.tracks,
            error=f"{type(e).__name__}: {e}",
        )
        raise
    state.finish_run(run_id, albums_checked=report.albums, tracks_added=report.tracks)
    return report
