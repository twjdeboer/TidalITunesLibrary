import pytest

from tidal_library_sync.client import Album, SavedTrack
from tidal_library_sync.dedupe import edition, plan_dedupe, run_dedupe, undo_dedupe
from tidal_library_sync.state import State


def S(track_id, album_id, album_title, isrc, title=None, artist="Band", streamable=True):
    return SavedTrack(
        id=track_id,
        title=title or isrc,
        version=None,
        artist=artist,
        isrc=isrc,
        album_id=album_id,
        album_title=album_title,
        streamable=streamable,
        added_at=f"2017-01-0{album_id % 9 + 1}T00:00:00.000Z",
    )


def H(album_id, title, artist="Band", available=True):
    return Album(
        id=album_id,
        title=title,
        artist=artist,
        num_tracks=0,
        added_at="2017-01-01T00:00:00.000Z",
        available=available,
    )


def removed(plan):
    return sorted(r.track.id for r in plan.removals)


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Murder the Mountains (Deluxe Version)", ("murder the mountains", True)),
        ("Simulation Theory (Super Deluxe)", ("simulation theory", True)),
        ("The Fat of the Land - Expanded Edition", ("the fat of the land", True)),
        ("In Absentia (Deluxe - Remastered)", ("in absentia", True)),
        ("Superunknown (20th Anniversary)", ("superunknown", True)),
        ("Stars (Collector's Edition)", ("stars", True)),
        ("Deadwing (Remastered)", ("deadwing (remastered)", False)),
        ("Sound &amp; Color", ("sound & color", False)),
    ],
)
def test_edition(title, expected):
    assert edition(title) == expected


def test_copies_on_other_instances_of_hearted_album_are_removed():
    tracks = [S(1, 10, "LP", "A"), S(2, 10, "LP", "B"), S(3, 20, "LP", "A"), S(4, 30, "LP", "B")]

    plan = plan_dedupe(tracks, [H(10, "LP")])

    assert removed(plan) == [3, 4]
    assert {r.kept.id for r in plan.removals} == {1, 2}


def test_loose_song_and_other_album_names_are_left_alone():
    tracks = [
        S(1, 10, "LP", "A"),
        S(2, 20, "LP", "X"),  # only saved once: by design
        S(3, 30, "Single", "A"),  # different album name
        S(4, 40, "LP", "A", artist="Other Band"),  # same name, other artist
    ]

    assert plan_dedupe(tracks, [H(10, "LP")]).removals == []


def test_deluxe_counts_as_same_album_and_hearted_copy_wins():
    tracks = [S(1, 10, "LP (Deluxe Edition)", "A"), S(2, 20, "LP", "A")]

    plan = plan_dedupe(tracks, [H(10, "LP (Deluxe Edition)")])

    assert removed(plan) == [2]


def test_without_hearted_copy_standard_edition_is_preferred():
    tracks = [S(1, 10, "LP (Deluxe)", "A"), S(2, 20, "LP", "A"), S(3, 10, "LP (Deluxe)", "B")]

    plan = plan_dedupe(tracks, [])

    assert removed(plan) == [1]


def test_standard_and_deluxe_both_hearted_unsaves_deluxe():
    tracks = [S(1, 10, "LP", "A"), S(2, 20, "LP (Deluxe)", "A"), S(3, 20, "LP (Deluxe)", "BONUS")]

    plan = plan_dedupe(tracks, [H(10, "LP"), H(20, "LP (Deluxe)")])

    assert [(u.album.id, u.reason) for u in plan.unsaves] == [(20, "deluxe")]
    assert removed(plan) == [2]  # the bonus track is not a duplicate: left to the sync


def test_dead_hearted_album_is_unsaved_when_another_hearted_copy_works():
    tracks = [S(1, 10, "LP", "A"), S(2, 20, "LP", "A")]

    plan = plan_dedupe(tracks, [H(10, "LP"), H(20, "LP", available=False)])

    assert [(u.album.id, u.reason) for u in plan.unsaves] == [(20, "unavailable")]
    assert removed(plan) == [2]
    assert plan.dead_without_alternative == []


def test_dead_album_from_state_counts_as_dead():
    tracks = [S(1, 10, "LP", "A"), S(2, 20, "LP", "A")]

    plan = plan_dedupe(tracks, [H(10, "LP"), H(20, "LP")], dead_ids={20})

    assert removed(plan) == [2]


def test_dead_hearted_album_without_alternative_is_reported():
    plan = plan_dedupe([S(1, 10, "LP", "A")], [H(10, "LP", available=False)])

    assert [a.id for a in plan.dead_without_alternative] == [10]
    assert plan.unsaves == []


def test_two_working_hearted_copies_are_only_reported():
    tracks = [S(1, 10, "LP", "A"), S(2, 20, "LP", "A")]

    plan = plan_dedupe(tracks, [H(10, "LP"), H(20, "LP")])

    assert plan.removals == [] and plan.unsaves == []
    assert [a.id for a in plan.groups[0].hearted_twice] == [10, 20]


def test_streamable_copy_is_kept_when_hearted_copy_is_not():
    tracks = [S(1, 10, "LP", "A", streamable=False), S(2, 20, "LP", "A"), S(3, 30, "LP", "A")]

    plan = plan_dedupe(tracks, [H(10, "LP")])

    # 1 stays (hearted), 2 stays (playable), 3 goes.
    assert removed(plan) == [3]


def test_without_hearted_copy_the_album_with_most_saves_wins():
    tracks = [S(1, 10, "LP", "A"), S(2, 20, "LP", "A"), S(3, 20, "LP", "B")]

    assert removed(plan_dedupe(tracks, [])) == [1]


class FakeClient:
    def __init__(self, tracks, albums):
        self.tracks = list(tracks)
        self.albums = list(albums)
        self.readded = []

    def favorite_albums(self):
        return list(self.albums)

    def saved_tracks(self):
        return list(self.tracks)

    def remove_favorite_tracks(self, track_ids):
        self.tracks = [t for t in self.tracks if t.id not in track_ids]

    def remove_favorite_album(self, album_id):
        self.albums = [a for a in self.albums if a.id != album_id]

    def add_favorite_tracks(self, track_ids, added_at=None):
        self.readded += [(t, added_at) for t in track_ids]

    def add_favorite_album(self, album_id, added_at=None):
        self.albums.append(H(album_id, "restored"))
        self.readded_albums = [*getattr(self, "readded_albums", []), (album_id, added_at)]


@pytest.fixture
def state():
    s = State(":memory:")
    yield s
    s.close()


def test_run_dedupe_applies_logs_and_undoes(state):
    tracks = [S(1, 10, "LP", "A"), S(2, 20, "LP", "A"), S(3, 30, "LP", "A")]
    client = FakeClient(tracks, [H(10, "LP"), H(20, "LP", available=False)])

    dry = run_dedupe(client, state, dry_run=True)
    assert len(dry.removals) == 2 and len(client.tracks) == 3

    run_dedupe(client, state)
    assert [t.id for t in client.tracks] == [1]
    assert [a.id for a in client.albums] == [10]

    assert undo_dedupe(client, state) == (1, 2)
    assert client.readded_albums == [(20, "2017-01-01T00:00:00.000Z")]
    assert sorted(client.readded) == [
        (2, "2017-01-03T00:00:00.000Z"),
        (3, "2017-01-04T00:00:00.000Z"),
    ]
    assert undo_dedupe(client, state) == (0, 0)
