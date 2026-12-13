"""Thin wrapper around tidalapi that returns plain data and never hides failures.

tidalapi's own ``*_paginated`` helpers log and swallow a failed page, returning a list
with a gap in it. For this tool a gap is dangerous (a missing page of favourite albums
would look like albums you removed), so pagination here is done by hand and any error
stops the run.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Protocol

import tidalapi

from .credentials import SecretStore

log = logging.getLogger(__name__)

PAGE_SIZE = 100  # Most TIDAL collection endpoints cap at 100 items per request.
ADD_BATCH = 50


@dataclass(frozen=True)
class Album:
    id: int
    title: str
    artist: str
    num_tracks: int


@dataclass(frozen=True)
class Track:
    id: int
    title: str
    isrc: str | None


class LibraryClient(Protocol):
    """What the sync logic needs from TIDAL. Implemented for real below, faked in tests."""

    def favorite_albums(self) -> list[Album]: ...
    def favorite_tracks(self) -> list[Track]: ...
    def album_tracks(self, album_id: int) -> list[Track]: ...
    def add_favorite_tracks(self, track_ids: list[int]) -> None: ...
    def remove_favorite_track(self, track_id: int) -> None: ...


class AlbumNotFound(Exception):
    pass


class IncompleteListError(Exception):
    pass


class TidalClient:
    def __init__(self, session: tidalapi.Session) -> None:
        self.session = session
        self.user_id = session.user.id

    def _pages(self, path: str) -> Iterator[dict]:
        offset = 0
        while True:
            page = self.session.request.map_request(
                path, params={"limit": PAGE_SIZE, "offset": offset}
            )
            items = page.get("items", [])
            total = page.get("totalNumberOfItems", 0)
            if not items and offset < total:
                # A short list would look like albums you unsaved, and their tracks
                # would be removed. Stop instead.
                raise IncompleteListError(f"{path}: got {offset} of {total} items")
            yield from items
            offset += len(items)
            if offset >= total:
                return

    def favorite_albums(self) -> list[Album]:
        albums = []
        for entry in self._pages(f"users/{self.user_id}/favorites/albums"):
            a = entry["item"]
            albums.append(
                Album(
                    id=int(a["id"]),
                    title=a.get("title") or "",
                    artist=(a.get("artist") or {}).get("name") or "",
                    num_tracks=int(a.get("numberOfTracks") or 0),
                )
            )
        return albums

    def favorite_tracks(self) -> list[Track]:
        return [
            _track(entry["item"]) for entry in self._pages(f"users/{self.user_id}/favorites/tracks")
        ]

    def album_tracks(self, album_id: int) -> list[Track]:
        try:
            return [_track(t) for t in self._pages(f"albums/{album_id}/tracks")]
        except tidalapi.exceptions.ObjectNotFound as e:
            raise AlbumNotFound(album_id) from e

    def add_favorite_tracks(self, track_ids: list[int]) -> None:
        favorites = self.session.user.favorites
        for i in range(0, len(track_ids), ADD_BATCH):
            batch = [str(t) for t in track_ids[i : i + ADD_BATCH]]
            if not favorites.add_track(batch):
                raise RuntimeError(f"TIDAL refused to save tracks {batch}")

    def remove_favorite_track(self, track_id: int) -> None:
        try:
            ok = self.session.user.favorites.remove_track(str(track_id))
        except tidalapi.exceptions.ObjectNotFound:
            return  # already gone
        if not ok:
            raise RuntimeError(f"TIDAL refused to unsave track {track_id}")


def _track(t: dict) -> Track:
    return Track(id=int(t["id"]), title=t.get("title") or "", isrc=t.get("isrc") or None)


def open_session(store: SecretStore) -> tidalapi.Session:
    """Restore the saved session, refreshing the access token if needed."""
    data = store.load()
    if not data:
        raise SystemExit("Not logged in. Run `tidal-sync login` first.")
    session = tidalapi.Session()
    ok = session.load_oauth_session(
        token_type=data["token_type"],
        access_token=data["access_token"],
        refresh_token=data.get("refresh_token"),
        expiry_time=data.get("expiry_time"),
    )
    if not ok or not session.check_login():
        raise SystemExit("Saved TIDAL login is no longer valid. Run `tidal-sync login` again.")
    return session


def login(store: SecretStore) -> tidalapi.Session:
    session = tidalapi.Session()
    session.login_oauth_simple(fn_print=print)
    if not session.check_login():
        raise SystemExit("Login did not complete.")
    save_session(session, store)
    return session


def save_session(session: tidalapi.Session, store: SecretStore) -> None:
    """Persist the tokens. Call after every run: TIDAL rotates the refresh token."""
    store.save(
        {
            "token_type": session.token_type,
            "access_token": session.access_token,
            "refresh_token": session.refresh_token,
            "expiry_time": session.expiry_time.isoformat() if session.expiry_time else None,
        }
    )
