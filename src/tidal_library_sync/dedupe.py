"""Remove duplicate saved tracks spread over several copies of the same album.

Importers such as TuneMyMusic match each song separately, so the songs of one album
can end up saved from several TIDAL copies ("instances") of it, some of which TIDAL
no longer serves. The sync then saves the complete hearted album, which doubles them.

Copies of an album are grouped by artist and album name, with edition suffixes such as
"(Deluxe Edition)" or "- Expanded Edition" ignored. Within a group, the same recording
(same ISRC) saved more than once is a duplicate, and one copy is kept:

1. copies on a hearted album TIDAL still serves are always kept (the sync wants them);
2. otherwise the best copy: streamable, then on a working album, then the standard
   rather than the deluxe edition, then on the copy of the album with the most of your
   saved tracks.

Album level, before that:

* a hearted album TIDAL no longer serves is unsaved when another hearted copy works;
* if both a standard and a deluxe edition are hearted, the deluxe one is unsaved;
* two working hearted copies of the same edition are only reported: you choose.

Songs saved under different album names (a single, a compilation) are never touched,
and neither is a song saved only once.
"""

from __future__ import annotations

import html
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from .client import Album, SavedTrack
from .state import State

EDITION = (
    r"deluxe|expanded|special edition|bonus|anniversary|collector'?s edition"
    r"|extended edition|extended version|tour edition"
)
# "(Deluxe Edition)", "[Super Deluxe]", "(Deluxe - Remastered)", "- Expanded Edition"
EDITION_RE = re.compile(
    rf"\s*(?:[(\[][^)\]]*\b(?:{EDITION})\b[^)\]]*[)\]]|\s-\s[^-]*\b(?:{EDITION})\b.*$)",
    re.IGNORECASE,
)


def norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(s or "")).strip().casefold()


def edition(title: str) -> tuple[str, bool]:
    """('Murder the Mountains (Deluxe Version)') -> ('murder the mountains', True)."""
    base, n = EDITION_RE.subn("", title)
    return norm(base), n > 0


class DedupeClient(Protocol):
    def favorite_albums(self) -> list[Album]: ...
    def saved_tracks(self) -> list[SavedTrack]: ...
    def remove_favorite_tracks(self, track_ids: list[int]) -> None: ...
    def remove_favorite_album(self, album_id: int) -> None: ...
    def add_favorite_tracks(self, track_ids: list[int], added_at: str | None = None) -> None: ...
    def add_favorite_album(self, album_id: int, added_at: str | None = None) -> None: ...


@dataclass(frozen=True)
class Removal:
    track: SavedTrack
    kept: SavedTrack


@dataclass(frozen=True)
class AlbumUnsave:
    album: Album
    reason: str  # "unavailable" or "deluxe"


@dataclass
class Group:
    artist: str
    title: str
    removals: list[Removal] = field(default_factory=list)
    unsaves: list[AlbumUnsave] = field(default_factory=list)
    hearted_twice: list[Album] = field(default_factory=list)


@dataclass
class DedupePlan:
    groups: list[Group] = field(default_factory=list)
    run_id: int | None = None
    dead_without_alternative: list[Album] = field(default_factory=list)

    @property
    def removals(self) -> list[Removal]:
        return [r for g in self.groups for r in g.removals]

    @property
    def unsaves(self) -> list[AlbumUnsave]:
        return [u for g in self.groups for u in g.unsaves]


def plan_dedupe(
    tracks: list[SavedTrack], hearted: list[Album], dead_ids: set[int] = frozenset()
) -> DedupePlan:
    albums = {a.id: a for a in hearted}
    dead = {a.id for a in hearted if not a.available} | set(dead_ids)
    titles = {t.album_id: t.album_title for t in tracks}
    titles.update({a.id: a.title for a in hearted})

    def is_deluxe(album_id: int) -> bool:
        return edition(titles.get(album_id, ""))[1]

    families: dict[tuple[str, str], list[SavedTrack]] = defaultdict(list)
    for t in tracks:
        families[(norm(t.artist), edition(t.album_title)[0])].append(t)

    plan = DedupePlan()
    handled_dead: set[int] = set()
    for (_artist, _title), copies_in_family in sorted(families.items()):
        album_ids = {t.album_id for t in copies_in_family}
        if len(album_ids) < 2:
            continue
        by_song: dict[object, list[SavedTrack]] = defaultdict(list)
        for t in copies_in_family:
            by_song[t.isrc or (norm(t.title), norm(t.version))].append(t)
        if all(len(c) == 1 for c in by_song.values()):
            continue

        first = copies_in_family[0]
        group = Group(artist=first.artist, title=edition(first.album_title)[0])
        alive = sorted(a for a in album_ids if a in albums and a not in dead)
        if alive:
            for a in sorted(album_ids & dead & albums.keys()):
                group.unsaves.append(AlbumUnsave(albums[a], "unavailable"))
                handled_dead.add(a)
        standard = [a for a in alive if not is_deluxe(a)]
        if standard and len(standard) < len(alive):
            for a in alive:
                if is_deluxe(a):
                    group.unsaves.append(AlbumUnsave(albums[a], "deluxe"))
            alive = standard
        if len(alive) > 1:
            group.hearted_twice = [albums[a] for a in alive]

        protected = set(alive)
        saved_per_album = Counter(t.album_id for t in copies_in_family)

        def rank(t: SavedTrack, saved_per_album: Counter = saved_per_album) -> tuple:
            return (
                not t.streamable,
                t.album_id in dead,
                is_deluxe(t.album_id),
                -saved_per_album[t.album_id],
                t.id,
            )

        for copies in by_song.values():
            if len(copies) < 2:
                continue
            keep = [c for c in copies if c.album_id in protected]
            if keep and not any(c.streamable for c in keep):
                playable = [c for c in copies if c not in keep and c.streamable]
                if playable:
                    keep.append(min(playable, key=rank))
            if not keep:
                keep = [min(copies, key=rank)]
            best = min(keep, key=rank)
            group.removals += [Removal(c, best) for c in copies if c not in keep]

        if group.removals or group.unsaves or group.hearted_twice:
            plan.groups.append(group)

    plan.dead_without_alternative = sorted(
        (albums[a] for a in dead & albums.keys() if a not in handled_dead),
        key=lambda a: (norm(a.artist), norm(a.title)),
    )
    return plan


def run_dedupe(
    client: DedupeClient,
    state: State,
    *,
    dry_run: bool = False,
    progress: Callable[[str], None] = lambda _msg: None,
) -> DedupePlan:
    run_id = state.start_run("dedupe", dry_run)
    try:
        hearted = client.favorite_albums()
        tracks = client.saved_tracks()
        plan = plan_dedupe(tracks, hearted, state.unavailable_album_ids())
        plan.run_id = run_id
        verb = "would " if dry_run else ""
        for g in plan.groups:
            label = f"{g.artist} - {g.title}"
            for u in g.unsaves:
                why = "TIDAL no longer serves it" if u.reason == "unavailable" else "deluxe edition"
                progress(f"{label}: {verb}unsave album {u.album.title!r} [{u.album.id}] ({why})")
                if not dry_run:
                    state.log_dedupe(
                        run_id,
                        "album",
                        u.album.id,
                        u.album.title,
                        u.album.id,
                        u.album.title,
                        u.album.added_at,
                        None,
                        u.reason,
                    )
                    client.remove_favorite_album(u.album.id)
            if g.removals:
                from_albums = sorted({r.track.album_id for r in g.removals})
                progress(
                    f"{label}: {verb}remove {len(g.removals)} duplicate tracks "
                    f"from {len(from_albums)} other cop{'y' if len(from_albums) == 1 else 'ies'}"
                )
                if not dry_run:
                    for r in g.removals:
                        t = r.track
                        state.log_dedupe(
                            run_id,
                            "track",
                            t.id,
                            t.title,
                            t.album_id,
                            t.album_title,
                            t.added_at,
                            r.kept.id,
                            "duplicate",
                        )
                    client.remove_favorite_tracks([r.track.id for r in g.removals])
            if g.hearted_twice:
                ids = ", ".join(f"{a.title!r} [{a.id}]" for a in g.hearted_twice)
                progress(f"{label}: hearted more than once, left for you to choose: {ids}")
    except BaseException as e:
        state.finish_run(run_id, error=f"{type(e).__name__}: {e}")
        raise
    state.finish_run(
        run_id,
        albums_checked=len(plan.groups),
        albums_removed=len(plan.unsaves),
        tracks_removed=len(plan.removals),
    )
    return plan


def undo_dedupe(
    client: DedupeClient,
    state: State,
    run_id: int | None = None,
    progress: Callable[[str], None] = lambda _msg: None,
) -> tuple[int, int]:
    """Save again what a dedupe run removed, with the original dates. Returns (albums, tracks)."""
    run_id = run_id or state.last_dedupe_run()
    if run_id is None:
        progress("No dedupe run to undo.")
        return 0, 0
    rows = state.dedupe_log(run_id)
    albums = [r for r in rows if r["kind"] == "album"]
    tracks = [r for r in rows if r["kind"] == "track"]
    for r in albums:
        client.add_favorite_album(r["item_id"], r["added_at"])
    by_date: dict[str | None, list[int]] = defaultdict(list)
    for r in tracks:
        by_date[r["added_at"]].append(r["item_id"])
    for added_at, ids in by_date.items():
        client.add_favorite_tracks(ids, added_at)
    state.mark_dedupe_undone(run_id)
    progress(f"Restored {len(albums)} albums and {len(tracks)} tracks from dedupe run #{run_id}.")
    return len(albums), len(tracks)
