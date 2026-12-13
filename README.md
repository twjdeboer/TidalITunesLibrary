# TIDAL library sync

Keeps your saved tracks in TIDAL in step with your saved albums:

* **Save an album** and all its tracks are saved too.
* **Unsave an album** and the tracks this tool saved for it are unsaved again. Tracks of
  that album you had already saved yourself before the sync stay.
* **Saved tracks without a saved album** are yours: they are never touched, and no
  album is ever saved because of a track.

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

* Tracks are matched by TIDAL track id. The same song on two albums (album, single,
  live, compilation) has a different id on each, so it is saved once per album.
* Unsaved albums are handled on the next run: the tracks the tool saved for them are
  unsaved, the album leaves the state, and the removals stay in the history.
* If more than 10 albums disappeared since the last run, the sync stops before changing
  anything, since that is more likely a TIDAL glitch than intent. Check with `--dry-run`,
  then rerun with `--allow-mass-removal`. The sync also stops if TIDAL returns an
  incomplete album list, so a glitch can never look like unsaved albums.
* An album that is no longer on TIDAL is recorded as unavailable and skipped.
* Progress is written after each album, so an interrupted or rate-limited run continues
  where it stopped next time.

The state is a SQLite database at `data/state.db` (git-ignored; override with `--state`
or `TIDAL_SYNC_STATE`). It holds every album checked, its track list, every track the
tool added or later removed, and a log of runs. Use `tidal-sync status` for a summary, or open it with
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
