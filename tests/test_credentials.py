import stat
from pathlib import Path

import pytest

from tidal_library_sync.credentials import FileStore

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_file_store_round_trip_is_private(tmp_path):
    store = FileStore(tmp_path / "sub" / "session.json")
    store.save({"access_token": "a", "refresh_token": "r"})

    assert store.load() == {"access_token": "a", "refresh_token": "r"}
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600

    store.clear()
    assert store.load() is None


def test_file_store_refuses_paths_inside_the_repo():
    with pytest.raises(SystemExit):
        FileStore(PROJECT_ROOT / "session.json")
