import random

import pytest

from tidal_library_sync.client import SavedTrack
from tidal_library_sync.shuffle import pick, run_shuffle
from tidal_library_sync.state import State


def S(i, streamable=True):
    return SavedTrack(
        id=i,
        title=f"t{i}",
        version=None,
        artist="x",
        isrc=f"I{i}",
        album_id=1,
        album_title="a",
        streamable=streamable,
        added_at=None,
    )


class FakeClient:
    def __init__(self, tracks):
        self.tracks = tracks
        self.playlists: dict[str, list[int]] = {}
        self.created = 0

    def saved_tracks(self):
        return list(self.tracks)

    def ensure_playlist(self, playlist_id, name, description):
        if playlist_id in self.playlists:
            return playlist_id
        self.created += 1
        pid = f"pl{self.created}"
        self.playlists[pid] = []
        return pid

    def replace_playlist_tracks(self, playlist_id, track_ids):
        self.playlists[playlist_id] = list(track_ids)


@pytest.fixture
def state():
    s = State(":memory:")
    yield s
    s.close()


def test_pick_skips_unplayable_and_already_picked():
    tracks = [S(1), S(2), S(3, streamable=False), S(4)]

    picks, new_round = pick(tracks, already={1}, size=2, rng=random.Random(0))

    assert {t.id for t in picks} == {2, 4}
    assert not new_round


def test_runs_cover_whole_collection_before_repeating(state):
    client = FakeClient([S(i) for i in range(10)])
    seen = []
    for _ in range(3):
        run_shuffle(client, state, size=3, rng=random.Random(1))
        seen += client.playlists["pl1"]

    assert len(seen) == 9 and len(set(seen)) == 9  # no repeats within a round
    assert client.created == 1  # same playlist refilled


def test_new_round_starts_when_collection_is_used_up(state):
    client = FakeClient([S(i) for i in range(5)])
    run_shuffle(client, state, size=4, rng=random.Random(2))
    first = set(client.playlists["pl1"])

    report = run_shuffle(client, state, size=4, rng=random.Random(2))

    assert report.new_round
    second = client.playlists["pl1"]
    assert len(second) == 4 and len(set(second)) == 4
    assert (set(range(5)) - first) <= set(second)  # the leftover track comes first in line


def test_playlist_deleted_in_app_is_recreated(state):
    client = FakeClient([S(i) for i in range(5)])
    run_shuffle(client, state, size=2)
    client.playlists.clear()

    run_shuffle(client, state, size=2)

    assert client.created == 2 and len(client.playlists["pl2"]) == 2


def test_dry_run_changes_nothing(state):
    client = FakeClient([S(i) for i in range(5)])

    report = run_shuffle(client, state, size=2, dry_run=True)

    assert len(report.picked) == 2
    assert client.playlists == {} and state.shuffle_picked() == set()
