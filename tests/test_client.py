from types import SimpleNamespace

from tidal_library_sync.client import TidalClient


class FakeRequest:
    def __init__(self, total):
        self.total = total
        self.calls = []

    def map_request(self, path, params):
        self.calls.append(params["offset"])
        # Server returns fewer than asked for, to check we advance by what we got.
        start, n = params["offset"], min(30, self.total - params["offset"])
        items = [
            {"created": "x", "item": {"id": i, "title": f"t{i}", "isrc": f"I{i}"}}
            for i in range(start, start + n)
        ]
        return {"items": items, "totalNumberOfItems": self.total}


def test_pagination_collects_every_page():
    req = FakeRequest(total=75)
    session = SimpleNamespace(request=req, user=SimpleNamespace(id=1))

    tracks = TidalClient(session).favorite_tracks()

    assert [t.id for t in tracks] == list(range(75))
    assert req.calls == [0, 30, 60]


def test_pagination_refuses_a_short_list():
    import pytest

    from tidal_library_sync.client import IncompleteListError

    class Truncating(FakeRequest):
        def map_request(self, path, params):
            if params["offset"] >= 30:
                return {"items": [], "totalNumberOfItems": self.total}
            return super().map_request(path, params)

    session = SimpleNamespace(request=Truncating(total=75), user=SimpleNamespace(id=1))
    with pytest.raises(IncompleteListError):
        TidalClient(session).favorite_albums()


def test_favourites_date_is_converted_to_utc_iso():
    from tidal_library_sync.client import to_utc_iso

    assert to_utc_iso("2017-11-14T21:24:31.000+0000") == "2017-11-14T21:24:31.000Z"
    assert to_utc_iso("2017-11-14T23:24:31.250+0200") == "2017-11-14T21:24:31.250Z"
    assert to_utc_iso(None) is None


def test_playlist_edit_is_retried_when_version_is_stale(monkeypatch):
    import requests

    from tidal_library_sync import client

    monkeypatch.setattr(client.time, "sleep", lambda _s: None)
    calls = {"action": 0, "reparse": 0}

    class Playlist:
        def _reparse(self):
            calls["reparse"] += 1

    def action():
        calls["action"] += 1
        if calls["action"] < 3:
            raise requests.HTTPError(response=SimpleNamespace(status_code=412))
        return True

    assert client._retry_stale(Playlist(), action) is True
    assert calls == {"action": 3, "reparse": 2}
