from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from .credentials import get_store

DEFAULT_STATE = Path(__file__).resolve().parents[2] / "data" / "state.db"


def _state_path(arg: str | None) -> Path:
    return Path(arg or os.environ.get("TIDAL_SYNC_STATE") or DEFAULT_STATE).expanduser()


def cmd_login(args: argparse.Namespace) -> int:
    from .client import login

    store = get_store()
    session = login(store)
    print(f"Logged in as TIDAL user {session.user.id}. Tokens saved to {store.describe()}.")
    return 0


def cmd_logout(args: argparse.Namespace) -> int:
    store = get_store()
    store.clear()
    print(f"Removed TIDAL tokens from {store.describe()}.")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    from .client import TidalClient, open_session, save_session
    from .state import State
    from .sync import MassRemovalRefused, run_sync

    store = get_store()
    session = open_session(store)
    state = State(_state_path(args.state))
    try:
        report = run_sync(
            TidalClient(session),
            state,
            full=args.full,
            dry_run=args.dry_run,
            allow_mass_removal=args.allow_mass_removal,
            progress=print,
        )
    except MassRemovalRefused as e:
        print(f"\nStopped, nothing changed: {e}")
        return 2
    finally:
        # TIDAL rotates the refresh token when it refreshes; keep the new one even if
        # the run failed half way, or the next run would be logged out.
        save_session(session, store)
        state.close()

    add, remove = ("Would add", "would remove") if args.dry_run else ("Added", "removed")
    unavailable = sum(r.unavailable for r in report.albums)
    print(
        f"\n{add} {report.tracks_added} tracks from {len(report.albums)} checked albums, "
        f"{remove} {report.tracks_removed} tracks from {len(report.removed)} unsaved albums "
        f"({report.albums_total} albums saved, {unavailable} unavailable)."
    )
    return 0


def cmd_backdate(args: argparse.Namespace) -> int:
    from .client import TidalClient, open_session, save_session
    from .state import State
    from .sync import run_backdate

    store = get_store()
    session = open_session(store)
    state = State(_state_path(args.state))
    try:
        report = run_backdate(
            TidalClient(session), state, dry_run=args.dry_run, pause=0.5, progress=print
        )
    finally:
        save_session(session, store)
        state.close()
    verb = "Would give" if args.dry_run else "Gave"
    print(
        f"\n{verb} {report.tracks} tracks on {report.albums} albums their album's date added"
        + (
            f" ({report.skipped_unsaved} you unsaved yourself were left alone)."
            if report.skipped_unsaved
            else "."
        )
    )
    return 0


def cmd_dedupe(args: argparse.Namespace) -> int:
    from .client import TidalClient, open_session, save_session
    from .dedupe import run_dedupe, undo_dedupe
    from .state import State

    store = get_store()
    session = open_session(store)
    state = State(_state_path(args.state))
    try:
        client = TidalClient(session)
        if args.undo is not None:
            undo_dedupe(client, state, args.undo or None, progress=print)
            print("Run `tidal-sync sync` to save the tracks of albums that were saved again.")
            return 0
        plan = run_dedupe(client, state, dry_run=args.dry_run, progress=print)
    finally:
        save_session(session, store)
        state.close()

    would, unsave = ("Would remove", "unsave") if args.dry_run else ("Removed", "unsaved")
    twice = sum(bool(g.hearted_twice) for g in plan.groups)
    print(
        f"\n{would} {len(plan.removals)} duplicate tracks and {unsave} {len(plan.unsaves)} albums "
        f"across {len(plan.groups)} albums. {twice} albums are hearted more than once."
    )
    if plan.dead_without_alternative:
        print("\nHearted albums TIDAL no longer serves, with no working copy among your saves:")
        for a in plan.dead_without_alternative:
            print(f"  {a.artist} - {a.title} [{a.id}]")
    if plan.unsaves and not args.dry_run:
        print(
            "\nNext: run `tidal-sync sync` to remove the tracks the sync had added for the "
            "unsaved albums (add --allow-mass-removal if it asks)."
        )
    if not args.dry_run and (plan.removals or plan.unsaves):
        print(f"Changed your mind? `tidal-sync dedupe --undo {plan.run_id}` restores this run.")
    return 0


def cmd_shuffle(args: argparse.Namespace) -> int:
    from .client import TidalClient, open_session, save_session
    from .shuffle import run_shuffle
    from .state import State

    store = get_store()
    session = open_session(store)
    state = State(_state_path(args.state))
    try:
        report = run_shuffle(
            TidalClient(session),
            state,
            size=args.size,
            name=args.name,
            dry_run=args.dry_run,
            progress=print,
        )
    finally:
        save_session(session, store)
        state.close()

    if args.dry_run:
        print(f"Would fill {args.name!r} with {len(report.picked)} tracks, starting with:")
        for t in report.picked[:10]:
            print(f"  {t.artist} - {t.title}")
    if report.new_round:
        print("Every playable track has been in the playlist once: started a new round.")
    print(
        f"{report.left_in_round} of {report.playable} playable saved tracks "
        f"still to come in this round."
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    from .state import State

    path = _state_path(args.state)
    if not path.exists():
        print(f"No sync has run yet (no state at {path}).")
        return 0
    state = State(path)
    s = state.summary()
    state.close()
    print(f"State: {path}")
    print(f"Albums synced:        {s['albums_synced']}")
    print(f"Albums unavailable:   {s['albums_unavailable']}")
    print(f"Tracks saved by tool: {s['tracks_saved_by_tool']}")
    print(f"Tracks it unsaved:    {s['tracks_unsaved_by_tool']}")
    print("\nRecent runs:")
    for r in s["recent_runs"]:
        flag = " (dry run)" if r["dry_run"] else ""
        if r["error"]:
            outcome = f"ERROR {r['error']}"
        elif r["mode"] == "dedupe":
            outcome = (
                f"-{r['tracks_removed'] or 0} duplicate tracks, -{r['albums_removed'] or 0} albums"
            )
        elif r["mode"] == "backdate":
            outcome = f"{r['tracks_added']} tracks given their album's date"
        else:
            outcome = f"+{r['tracks_added']} / -{r['tracks_removed'] or 0} tracks"
        print(
            f"  #{r['run_id']} {r['started_at']} {r['mode']}{flag}: "
            f"{r['albums_checked']} albums checked, {outcome}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tidal-sync",
        description="Keep your saved TIDAL tracks in step with your saved albums.",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("login", help="log in to TIDAL and store the tokens securely").set_defaults(
        func=cmd_login
    )
    sub.add_parser("logout", help="delete the stored TIDAL tokens").set_defaults(func=cmd_logout)

    s = sub.add_parser("sync", help="apply album changes to saved tracks (only what changed)")
    s.add_argument("--full", action="store_true", help="re-check every saved album, not just new")
    s.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    s.add_argument(
        "--allow-mass-removal",
        action="store_true",
        help="go ahead even if more than 10 albums were unsaved since the last run",
    )
    s.add_argument("--state", help="path of the state database (default: ./data/state.db)")
    s.set_defaults(func=cmd_sync)

    b = sub.add_parser(
        "backdate", help="give tracks the sync added their album's date added (one-off)"
    )
    b.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    b.add_argument("--state", help="path of the state database")
    b.set_defaults(func=cmd_backdate)

    d = sub.add_parser(
        "dedupe", help="remove duplicate tracks spread over copies of the same album"
    )
    d.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    d.add_argument(
        "--undo",
        nargs="?",
        const=0,
        type=int,
        metavar="RUN",
        help="restore what a dedupe run removed (default: latest; `status` lists runs)",
    )
    d.add_argument("--state", help="path of the state database")
    d.set_defaults(func=cmd_dedupe)

    sh = sub.add_parser(
        "shuffle", help="refill a private playlist with random tracks from your whole collection"
    )
    sh.add_argument("--size", type=int, default=500, help="number of tracks (default: 500)")
    sh.add_argument("--name", default="Shuffle all", help="playlist name (default: Shuffle all)")
    sh.add_argument("--dry-run", action="store_true", help="show the picks, change nothing")
    sh.add_argument("--state", help="path of the state database")
    sh.set_defaults(func=cmd_shuffle)

    st = sub.add_parser("status", help="show what has been synced so far")
    st.add_argument("--state", help="path of the state database")
    st.set_defaults(func=cmd_status)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\nInterrupted. Albums finished so far are saved; the next run continues.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
