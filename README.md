# TIDAL library sync

Makes sure every track on every album you saved in TIDAL is also in your saved tracks.

It only works one way. A saved track whose album you did not save stays as it is, and
no album is ever saved because of a track.

## Setup

Requires [uv](https://docs.astral.sh/uv/) (`brew install uv`).

```bash
uv sync
uv run tidal-sync login     # prints a link: open it, approve, done
uv run tidal-sync sync --dry-run
uv run tidal-sync sync
uv run tidal-sync status
```

## How a sync works

| Run | What it checks |
|---|---|
| First run | Every saved album, every track. |
| Later runs (default) | Albums saved since the last run, plus albums whose track count changed on TIDAL (only their new tracks). If nothing changed, a run takes a few requests. |
| `--full` | Every saved album again. This also re-saves tracks you unsaved on purpose. |

* A track counts as already saved if its TIDAL id is in your saved tracks, or if you
  saved the same recording (same ISRC) from another release, such as the single.
  Pass `--strict-ids` to match on TIDAL id only.
* An album you unsave is dropped from the state. The tracks it added stay saved.
* An album that is no longer on TIDAL is recorded as unavailable and skipped.
* Progress is written after each album, so an interrupted or rate-limited run continues
  where it stopped next time.

The state is a SQLite database at `data/state.db` (git-ignored; override with `--state`
or `TIDAL_SYNC_STATE`). It holds every album checked, its track list, every track the
tool added, and a log of runs. Use `tidal-sync status` for a summary, or open it with
`sqlite3 data/state.db`.

## Secrets

TIDAL logs in with a device link, so there is no password to store, only OAuth tokens.
They give full access to your account, so they never touch the project folder:

* **Default: your OS keychain** through [`keyring`](https://pypi.org/project/keyring/).
  On macOS they appear in Keychain Access under `tidal-library-sync`.
* **Headless machines**: set `TIDAL_SYNC_SECRET_BACKEND=file`. Tokens go to
  `~/.config/tidal-library-sync/session.json` (or `TIDAL_SYNC_SESSION_FILE`) with
  `0600` permissions. The tool refuses a path inside the repository.

TIDAL replaces the refresh token whenever it refreshes, so the tool saves the tokens
again after every run, including failed ones. `tidal-sync logout` deletes them.

As a safety net, `.gitignore` excludes `.env`, session files and `data/`, and
`.pre-commit-config.yaml` runs [gitleaks](https://github.com/gitleaks/gitleaks) before
each commit once you enable it:

```bash
uvx pre-commit install
```

## Development

```bash
uv run pytest
uv run ruff check . && uv run ruff format .
```
