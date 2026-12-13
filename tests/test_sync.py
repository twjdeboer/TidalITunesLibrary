import pytest

from tidal_library_sync.client import Album, AlbumNotFound, Track
from tidal_library_sync.state import State
from tidal_library_sync.sync import MassRemovalRefused, run_sync


class FakeClient:
    def __init__(self, albums: dict[Album, list[Track]], saved: list[Track]):
        self.albums = albums
        self.saved = list(saved)
        self.album_calls: list[int] = []
        self.favorite_track_calls = 0
        self.gone: set[int] = set()
        self.removed: list[int] = []

    def favorite_albums(self):
        return list(self.albums)

    def favorite_tracks(self):
        self.favorite_track_calls += 1
        return list(self.saved)

    def album_tracks(self, album_id):
        self.album_calls.append(album_id)
        if album_id in self.gone:
            raise AlbumNotFound(album_id)
        return next(t for a, t in self.albums.items() if a.id == album_id)

    def add_favorite_tracks(self, track_ids):
        by_id = {t.id: t for ts in self.albums.values() for t in ts}
        self.saved.extend(by_id[i] for i in track_ids)

    def remove_favorite_track(self, track_id):
        self.removed.append(track_id)
        self.saved = [t for t in self.saved if t.id != track_id]

    def saved_ids(self):
        return {t.id for t in self.saved}


def T(i, isrc=None):
    return Track(id=i, title=f"t{i}", isrc=isrc or f"ISRC{i}")


def A(i, n):
    return Album(id=i, title=f"a{i}", artist="x", num_tracks=n)


@pytest.fixture
def state():
    s = State(":memory:")
    yield s
    s.close()


def test_adds_missing_album_tracks_and_keeps_loose_tracks(state):
    loose = T(99)
    client = FakeClient({A(1, 3): [T(1), T(2), T(3)]}, saved=[T(2), loose])

    report = run_sync(client, state)

    assert report.tracks_added == 2
    assert client.saved_ids() == {1, 2, 3, 99}


def test_second_run_without_changes_does_no_album_work(state):
    client = FakeClient({A(1, 2): [T(1), T(2)]}, saved=[])
    run_sync(client, state)
    client.album_calls.clear()
    client.favorite_track_calls = 0

    report = run_sync(client, state)

    assert report.tracks_added == 0
    assert client.album_calls == []
    assert client.favorite_track_calls == 0


def test_only_new_albums_are_checked(state):
    client = FakeClient({A(1, 1): [T(1)]}, saved=[])
    run_sync(client, state)
    client.albums[A(2, 2)] = [T(2), T(3)]
    client.album_calls.clear()

    report = run_sync(client, state)

    assert client.album_calls == [2]
    assert report.tracks_added == 2


def test_track_unsaved_on_purpose_is_not_re_added(state):
    client = FakeClient({A(1, 2): [T(1), T(2)]}, saved=[])
    run_sync(client, state)
    client.saved = [t for t in client.saved if t.id != 1]

    run_sync(client, state)
    assert 1 not in client.saved_ids()

    run_sync(client, state, full=True)
    assert 1 in client.saved_ids()


def test_album_with_new_tracks_only_adds_the_new_ones(state):
    client = FakeClient({A(1, 2): [T(1), T(2)]}, saved=[])
    run_sync(client, state)
    client.saved = [t for t in client.saved if t.id != 1]  # unsaved on purpose
    del client.albums[A(1, 2)]
    client.albums[A(1, 3)] = [T(1), T(2), T(3)]  # deluxe edition gained a track

    report = run_sync(client, state)

    assert [t.id for r in report.albums for t in r.added] == [3]
    assert client.saved_ids() == {2, 3}


def test_same_song_on_two_albums_is_saved_for_each(state):
    single = Track(id=500, title="song (single)", isrc="SAME")
    client = FakeClient(
        {A(1, 1): [Track(1, "song (album)", "SAME")], A(2, 1): [Track(2, "song (live)", "SAME")]},
        saved=[single],
    )

    assert run_sync(client, state).tracks_added == 2
    assert client.saved_ids() == {1, 2, 500}


def test_dry_run_changes_nothing(state):
    client = FakeClient({A(1, 2): [T(1), T(2)]}, saved=[])

    report = run_sync(client, state, dry_run=True)

    assert report.tracks_added == 2
    assert client.saved == []
    assert state.known_albums() == {}


def test_unsaved_album_removes_the_tracks_it_added(state):
    loose = T(99)
    client = FakeClient({A(1, 3): [T(1), T(2), T(3)], A(2, 1): [T(4)]}, saved=[T(2), loose])
    run_sync(client, state)
    del client.albums[A(1, 3)]

    report = run_sync(client, state)

    # 1 and 3 were added by the sync; 2 was saved by hand before, 99 is a loose track.
    assert sorted(client.removed) == [1, 3]
    assert client.saved_ids() == {2, 4, 99}
    assert report.removed[0].kept == 1
    assert set(state.known_albums()) == {2}
    assert state.summary()["tracks_unsaved_by_tool"] == 2


def test_unsaved_album_skips_tracks_already_unsaved_by_hand(state):
    client = FakeClient({A(1, 2): [T(1), T(2)]}, saved=[])
    run_sync(client, state)
    client.saved = [t for t in client.saved if t.id != 1]
    client.albums.clear()

    run_sync(client, state)

    assert client.removed == [2]


def test_resaving_an_album_adds_its_tracks_again(state):
    client = FakeClient({A(1, 1): [T(1)]}, saved=[])
    run_sync(client, state)
    albums = dict(client.albums)
    client.albums.clear()
    run_sync(client, state)
    client.albums.update(albums)

    run_sync(client, state)
    assert client.saved_ids() == {1}

    client.albums.clear()
    run_sync(client, state)
    assert client.saved_ids() == set()


def test_dry_run_reports_removals_without_doing_them(state):
    client = FakeClient({A(1, 1): [T(1)]}, saved=[])
    run_sync(client, state)
    client.albums.clear()

    report = run_sync(client, state, dry_run=True)

    assert report.tracks_removed == 1
    assert client.removed == []
    assert set(state.known_albums()) == {1}


def test_mass_removal_is_refused_without_flag(state):
    client = FakeClient({A(i, 1): [T(i)] for i in range(12)}, saved=[])
    run_sync(client, state)
    client.albums.clear()

    with pytest.raises(MassRemovalRefused):
        run_sync(client, state)
    assert client.removed == []
    assert len(client.saved) == 12

    run_sync(client, state, allow_mass_removal=True)
    assert client.saved == []


def test_interrupted_removal_finishes_next_run(state):
    client = FakeClient({A(1, 2): [T(1), T(2)]}, saved=[])
    run_sync(client, state)
    client.albums.clear()
    original = client.remove_favorite_track

    def flaky(track_id):
        if track_id == 2:
            raise RuntimeError("network")
        original(track_id)

    client.remove_favorite_track = flaky
    with pytest.raises(RuntimeError):
        run_sync(client, state)
    assert set(state.known_albums()) == {1}

    client.remove_favorite_track = original
    run_sync(client, state)
    assert client.saved == []
    assert state.known_albums() == {}


def test_unavailable_album_is_recorded_and_skipped_next_time(state):
    client = FakeClient({A(1, 1): [T(1)]}, saved=[])
    client.gone.add(1)
    run_sync(client, state)
    assert state.known_albums()[1]["status"] == "unavailable"
    client.album_calls.clear()

    run_sync(client, state)

    assert client.album_calls == []


def test_failure_keeps_finished_albums_and_logs_error(state):
    client = FakeClient({A(1, 1): [T(1)], A(2, 1): [T(2)]}, saved=[])
    original = client.album_tracks

    def flaky(album_id):
        if album_id == 2:
            raise RuntimeError("rate limited")
        return original(album_id)

    client.album_tracks = flaky
    with pytest.raises(RuntimeError):
        run_sync(client, state)

    assert set(state.known_albums()) == {1}
    assert "rate limited" in state.summary()["recent_runs"][0]["error"]

    client.album_tracks = original
    client.album_calls.clear()
    run_sync(client, state)
    assert client.album_calls == [2]
