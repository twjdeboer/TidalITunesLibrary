"""Fill a private playlist with random tracks from your whole saved collection.

TIDAL apps tend to shuffle only the part of a long list they have loaded, so shuffling
10,000 saved tracks keeps playing the same corner of the library. A playlist whose
order is already random sidesteps that: play it in order and it covers everything.

Each run replaces the playlist's contents. Tracks already picked are remembered, so
successive runs work through the whole collection before any track comes back; when
everything has been picked once, a new round starts.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from .client import SavedTrack
from .state import State

DEFAULT_NAME = "Shuffle all"
DESCRIPTION = "Random tracks from all your saved tracks. Refreshed by tidal-sync shuffle."


class ShuffleClient(Protocol):
    def saved_tracks(self) -> list[SavedTrack]: ...
    def ensure_playlist(self, playlist_id: str | None, name: str, description: str) -> str: ...
    def replace_playlist_tracks(self, playlist_id: str, track_ids: list[int]) -> None: ...


@dataclass
class ShuffleReport:
    playlist_id: str | None
    picked: list[SavedTrack]
    playable: int
    left_in_round: int  # tracks not picked yet in this round, after this run
    new_round: bool


def pick(
    tracks: list[SavedTrack], already: set[int], size: int, rng: random.Random
) -> tuple[list[SavedTrack], bool]:
    """Pick ``size`` tracks, preferring ones not picked yet. Returns (picks, new round)."""
    playable = list({t.id: t for t in tracks if t.streamable}.values())
    fresh = [t for t in playable if t.id not in already]
    if len(fresh) >= size:
        return rng.sample(fresh, size), False
    # Round complete: take what is left, then start over for the rest.
    rest = [t for t in playable if t.id not in {f.id for f in fresh}]
    picks = fresh + rng.sample(rest, min(size - len(fresh), len(rest)))
    rng.shuffle(picks)
    return picks, True


def run_shuffle(
    client: ShuffleClient,
    state: State,
    *,
    size: int = 500,
    name: str = DEFAULT_NAME,
    dry_run: bool = False,
    rng: random.Random | None = None,
    progress: Callable[[str], None] = lambda _msg: None,
) -> ShuffleReport:
    rng = rng or random.Random()
    tracks = client.saved_tracks()
    already = state.shuffle_picked()
    picks, new_round = pick(tracks, already, size, rng)
    playable = len({t.id for t in tracks if t.streamable})

    playlist_id = state.get_meta(f"shuffle_playlist:{name}")
    if not dry_run:
        playlist_id = client.ensure_playlist(playlist_id, name, DESCRIPTION)
        state.set_meta(f"shuffle_playlist:{name}", playlist_id)
        client.replace_playlist_tracks(playlist_id, [t.id for t in picks])
        if new_round:
            # The tracks left over from the old round count for the new one too.
            state.reset_shuffle()
        state.record_shuffle_picks(t.id for t in picks)
        progress(f"Filled playlist {name!r} with {len(picks)} random tracks.")

    picked_now = state.shuffle_picked() if not dry_run else already | {t.id for t in picks}
    left = len({t.id for t in tracks if t.streamable} - picked_now)
    return ShuffleReport(playlist_id, picks, playable, left, new_round)
