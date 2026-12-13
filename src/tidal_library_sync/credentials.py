"""Storage for the TIDAL OAuth session (access + refresh token).

TIDAL uses a device-login flow, so there is no password to store: only the OAuth
tokens it hands back. Those are as good as a password for your account, so they are
kept out of the repository:

* ``keyring`` (default): the OS credential store. On macOS that is the login Keychain,
  on Windows the Credential Manager, on Linux the Secret Service.
* ``file``: a JSON file with 0600 permissions, for headless machines with no keychain.
  Its path comes from ``TIDAL_SYNC_SESSION_FILE`` and must be outside the repository.

TIDAL rotates refresh tokens on every refresh, so the session must be saved again after
each run; :func:`get_store` returns an object with ``load``/``save``/``clear`` for that.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
from pathlib import Path
from typing import Protocol

SERVICE = "tidal-library-sync"
ACCOUNT = "oauth-session"
DEFAULT_SESSION_FILE = Path("~/.config/tidal-library-sync/session.json")


class SecretStore(Protocol):
    def load(self) -> dict | None: ...
    def save(self, data: dict) -> None: ...
    def clear(self) -> None: ...
    def describe(self) -> str: ...


class KeyringStore:
    def __init__(self) -> None:
        import keyring  # imported lazily so the file backend works without a keychain

        self._keyring = keyring

    def load(self) -> dict | None:
        raw = self._keyring.get_password(SERVICE, ACCOUNT)
        return json.loads(raw) if raw else None

    def save(self, data: dict) -> None:
        self._keyring.set_password(SERVICE, ACCOUNT, json.dumps(data))

    def clear(self) -> None:
        from keyring.errors import PasswordDeleteError

        with contextlib.suppress(PasswordDeleteError):
            self._keyring.delete_password(SERVICE, ACCOUNT)

    def describe(self) -> str:
        backend = type(self._keyring.get_keyring()).__name__
        return f"OS keychain ({backend}), service '{SERVICE}'"


class FileStore:
    def __init__(self, path: Path) -> None:
        self.path = path.expanduser().resolve()
        _refuse_inside_repo(self.path)

    def load(self) -> dict | None:
        if not self.path.exists():
            return None
        return json.loads(self.path.read_text())

    def save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Create with 0600 from the start so the token is never world-readable.
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)

    def describe(self) -> str:
        return f"file {self.path}"


def _refuse_inside_repo(path: Path) -> None:
    project_root = Path(__file__).resolve().parents[2]
    if path.is_relative_to(project_root):
        raise SystemExit(
            f"Refusing to keep TIDAL tokens at {path}: that is inside the project folder "
            f"({project_root}) and could end up in git. Pick a path outside it."
        )


def get_store() -> SecretStore:
    backend = os.environ.get("TIDAL_SYNC_SECRET_BACKEND", "keyring").lower()
    if backend == "keyring":
        return KeyringStore()
    if backend == "file":
        path = Path(os.environ.get("TIDAL_SYNC_SESSION_FILE", str(DEFAULT_SESSION_FILE)))
        return FileStore(path)
    raise SystemExit(f"Unknown TIDAL_SYNC_SECRET_BACKEND {backend!r}; use 'keyring' or 'file'.")
