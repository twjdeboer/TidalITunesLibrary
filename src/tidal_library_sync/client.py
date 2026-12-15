"""Thin wrapper around tidalapi that returns plain data and never hides failures.

tidalapi's own ``*_paginated`` helpers log and swallow a failed page, returning a list
with a gap in it. For this tool a gap is dangerous (a missing page of favourite albums
would look like albums you removed), so pagination here is done by hand and any error
stops the run.
"""

from __future__ import annotations

import html
import json
import logging
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

import requests
import tidalapi

from .credentials import SecretStore

log = logging.getLogger(__name__)

PAGE_SIZE = 100  # Most TIDAL collection endpoints cap at 100 items per request.
ADD_BATCH = 50  # Max items per add/remove request on the collection API.
PLAYLIST_BATCH = 100  # Max tracks per add-to-playlist request.
COLLECTION_PATH = "userCollection{kind}/me/relationships/items"  # kind: Tracks, Albums


@dataclass(frozen=True)
class Album:
    id: int
    title: str
    artist: str
    num_tracks: int
    # When you saved the album, as an ISO 8601 UTC string ("2017-11-14T21:24:31.000Z").
    # Not part of equality: the same album saved at another time is the same album.
    added_at: str | None = field(default=None, compare=False)
    # False when TIDAL no longer serves the album (opening it gives an error).
    available: bool = field(default=True, compare=False)


@dataclass(frozen=True)
class Track:
    id: int
    title: str
    isrc: str | None


@dataclass(frozen=True)
class SavedTrack:
    """A track in your saved tracks, with what dedupe needs to choose between copies."""

    id: int
    title: str
    version: str | None
    artist: str
    isrc: str | None
    album_id: int
    album_title: str
    streamable: bool
    added_at: str | None  # date added, ISO 8601 UTC


class LibraryClient(Protocol):
    """What the sync logic needs from TIDAL. Implemented for real below, faked in tests."""

    def favorite_albums(self) -> list[Album]: ...
    def favorite_tracks(self) -> list[Track]: ...
    def album_tracks(self, album_id: int) -> list[Track]: ...
    def add_favorite_tracks(self, track_ids: list[int], added_at: str | None = None) -> None: ...
    def readd_favorite_tracks(self, track_ids: list[int], added_at: str) -> None: ...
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
                    title=html.unescape(a.get("title") or ""),
                    artist=html.unescape((a.get("artist") or {}).get("name") or ""),
                    num_tracks=int(a.get("numberOfTracks") or 0),
                    added_at=to_utc_iso(entry.get("created")),
                    available=a.get("allowStreaming") is not False,
                )
            )
        return albums

    def favorite_tracks(self) -> list[Track]:
        return [
            _track(entry["item"]) for entry in self._pages(f"users/{self.user_id}/favorites/tracks")
        ]

    def saved_tracks(self) -> list[SavedTrack]:
        out = []
        for entry in self._pages(f"users/{self.user_id}/favorites/tracks"):
            t = entry["item"]
            album = t.get("album") or {}
            out.append(
                SavedTrack(
                    id=int(t["id"]),
                    title=html.unescape(t.get("title") or ""),
                    version=t.get("version") or None,
                    artist=html.unescape((t.get("artist") or {}).get("name") or ""),
                    isrc=t.get("isrc") or None,
                    album_id=int(album.get("id") or 0),
                    album_title=html.unescape(album.get("title") or ""),
                    streamable=bool(t.get("allowStreaming")),
                    added_at=to_utc_iso(entry.get("created")),
                )
            )
        return out

    def album_tracks(self, album_id: int) -> list[Track]:
        try:
            return [_track(t) for t in self._pages(f"albums/{album_id}/tracks")]
        except tidalapi.exceptions.ObjectNotFound as e:
            raise AlbumNotFound(album_id) from e

    def _collection(self, method: str, items: list[dict], kind: str = "Tracks") -> dict:
        """Add to or remove from your saved tracks or albums through TIDAL's collection API.

        Unlike the older favourites API, it lets the client set the date added.
        """
        response = self.session.request.request(
            method,
            COLLECTION_PATH.format(kind=kind),
            params={"countryCode": self.session.country_code},
            data=json.dumps({"data": items}),
            headers={
                "accept": "application/vnd.api+json",
                "content-type": "application/vnd.api+json",
            },
            base_url=self.session.config.openapi_v2_location,
        )
        return response.json() if response.content else {}

    def _post(self, batch: list[int], added_at: str | None) -> set[int]:
        """Save tracks; return the ids TIDAL actually added (not skipped as present)."""
        meta = {"meta": {"addedAt": added_at}} if added_at else {}
        body = self._collection("POST", [{"id": str(t), "type": "tracks", **meta} for t in batch])
        added = {int(d["id"]) for d in body.get("data", [])}
        skipped = {int(d["id"]): d.get("reason") for d in body.get("meta", {}).get("skipped", [])}
        unknown = set(batch) - added - {t for t, r in skipped.items() if r == "ALREADY_PRESENT"}
        if unknown:
            raise RuntimeError(f"TIDAL did not save tracks {sorted(unknown)}: {skipped}")
        return added

    def add_favorite_tracks(self, track_ids: list[int], added_at: str | None = None) -> None:
        for i in range(0, len(track_ids), ADD_BATCH):
            self._post(track_ids[i : i + ADD_BATCH], added_at)

    def readd_favorite_tracks(self, track_ids: list[int], added_at: str) -> None:
        """Unsave and save again with ``added_at`` as the date added.

        TIDAL ignores the date for a track that is already saved, so this is the only
        way to change it. If saving again fails, it is retried without the date so the
        track is never left unsaved.
        """
        for i in range(0, len(track_ids), ADD_BATCH):
            batch = track_ids[i : i + ADD_BATCH]
            self._collection("DELETE", [{"id": str(t), "type": "tracks"} for t in batch])
            try:
                added = self._post(batch, added_at)
            except Exception:
                log.exception("Saving %s again with a date failed; saving without one", batch)
                self._post(batch, None)
                raise
            if added != set(batch):
                raise RuntimeError(f"TIDAL kept the old date for {sorted(set(batch) - added)}")

    def remove_favorite_tracks(self, track_ids: list[int]) -> None:
        for i in range(0, len(track_ids), ADD_BATCH):
            batch = track_ids[i : i + ADD_BATCH]
            self._collection("DELETE", [{"id": str(t), "type": "tracks"} for t in batch])

    def remove_favorite_album(self, album_id: int) -> None:
        try:
            ok = self.session.user.favorites.remove_album(str(album_id))
        except tidalapi.exceptions.ObjectNotFound:
            return
        if not ok:
            raise RuntimeError(f"TIDAL refused to unsave album {album_id}")

    def add_favorite_album(self, album_id: int, added_at: str | None = None) -> None:
        """Heart an album, optionally with a given date added (ISO 8601 UTC)."""
        meta = {"meta": {"addedAt": added_at}} if added_at else {}
        body = self._collection("POST", [{"id": str(album_id), "type": "albums", **meta}], "Albums")
        done = {int(d["id"]) for d in body.get("data", [])}
        skipped = {int(d["id"]) for d in body.get("meta", {}).get("skipped", [])}
        if album_id not in done | skipped:
            raise RuntimeError(f"TIDAL did not save album {album_id}: {body}")

    def ensure_playlist(self, playlist_id: str | None, name: str, description: str) -> str:
        """Return the id of your playlist ``playlist_id``, or create a private one."""
        if playlist_id:
            try:
                playlist = self.session.playlist(playlist_id)
                if isinstance(playlist, tidalapi.playlist.UserPlaylist):
                    return str(playlist.id)
            except tidalapi.exceptions.ObjectNotFound:
                pass  # deleted in the app: make a new one
        playlist = self.session.user.create_playlist(name, description)
        if playlist.public:
            playlist.set_playlist_private()
        return str(playlist.id)

    def replace_playlist_tracks(self, playlist_id: str, track_ids: list[int]) -> None:
        playlist = self.session.playlist(playlist_id)
        while playlist.num_tracks:
            indices = range(min(playlist.num_tracks, PLAYLIST_BATCH // 2))
            if not _retry_stale(playlist, lambda i=indices: playlist.remove_by_indices(i)):
                raise RuntimeError(f"TIDAL refused to empty playlist {playlist_id}")
        for i in range(0, len(track_ids), PLAYLIST_BATCH):
            batch = [str(t) for t in track_ids[i : i + PLAYLIST_BATCH]]
            _retry_stale(playlist, lambda b=batch: playlist.add(b))

    def remove_favorite_track(self, track_id: int) -> None:
        try:
            ok = self.session.user.favorites.remove_track(str(track_id))
        except tidalapi.exceptions.ObjectNotFound:
            return  # already gone
        if not ok:
            raise RuntimeError(f"TIDAL refused to unsave track {track_id}")


def _retry_stale(playlist, action, attempts: int = 6):
    """Run a playlist edit, retrying when TIDAL says our playlist version is stale.

    Edits carry the playlist's version (ETag). Right after a change TIDAL can still hand
    out the old version for a moment, and the next edit then fails with 412.
    """
    for attempt in range(attempts):
        try:
            return action()
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code != 412 or attempt == attempts - 1:
                raise
            time.sleep(0.5 * (attempt + 1))
            playlist._reparse()  # fetch the current version (tidalapi has no public way)


def to_utc_iso(created: str | None) -> str | None:
    """'2017-11-14T21:24:31.000+0000' (favourites API) -> '2017-11-14T21:24:31.000Z'."""
    if not created:
        return None
    try:
        ts = datetime.strptime(created, "%Y-%m-%dT%H:%M:%S.%f%z").astimezone(UTC)
    except ValueError:
        try:
            ts = datetime.fromisoformat(created).astimezone(UTC)
        except ValueError:
            log.warning("Unexpected date %r from TIDAL; tracks will get today's date", created)
            return None
    return ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z"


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
