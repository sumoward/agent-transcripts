from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from . import index
from .prune import prune, restore, sizes
from .sources import connect, locations, timestamp


def _count(value):
    try:
        number = int(value)
    except ValueError:
        number = -1
    if number < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative integer")
    return number


def _age(value):
    try:
        days = float(value)
    except ValueError:
        days = -1
    if not math.isfinite(days) or days <= 0:
        raise argparse.ArgumentTypeError("expected a positive number of days")
    return days


def _paths(parser, *, subcommand=False):
    options = {"default": argparse.SUPPRESS} if subcommand else {}
    parser.add_argument("--devin-dir", type=Path, help="Devin CLI data directory", **options)
    parser.add_argument("--devin-db", type=Path, help="path to Devin's sessions.db", **options)
    parser.add_argument("--claude-dir", type=Path, help="Claude Code projects directory", **options)
    parser.add_argument("--index-db", type=Path, help="path to the search index", **options)


def _output_options(parser):
    parser.add_argument("--agent", choices=("devin", "claude"))
    parser.add_argument("--json", action="store_true", help="emit a JSON array")


def _maintenance_options(parser):
    parser.add_argument("--force", action="store_true", help="skip the Devin process check, not SQLite locks")
    parser.add_argument("--backup-dir", type=Path, help="parent directory for new backups")


def parser():
    root = argparse.ArgumentParser(description="Search local transcripts and maintain Devin's session database.")
    _paths(root)
    commands = root.add_subparsers(dest="action", required=True)
    build = commands.add_parser("index", help="build or refresh the local search index")
    search = commands.add_parser("search", help="find a literal substring in indexed transcripts")
    _output_options(search)
    search.add_argument("query", nargs="?", default="", help="literal text to find")
    search.add_argument("--session", help="exact session ID")
    search.add_argument("--branch", help="exact recorded Git branch")
    search.add_argument("--cwd", help="exact recorded working directory")
    search.add_argument("--command", nargs="?", const="", help="only commands; optionally match a substring")
    search.add_argument("--since", help="oldest record date/time (ISO 8601 or Unix seconds)")
    search.add_argument("--limit", type=_count, default=50)
    show = commands.add_parser("show", help="show indexed records for a session ID")
    _output_options(show)
    show.add_argument("session")
    listing = commands.add_parser("sessions", help="list indexed sessions")
    _output_options(listing)
    maintenance = commands.add_parser("prune", help="plan or apply Devin session retention")
    maintenance.add_argument("--older-than", type=_age, metavar="DAYS", help="select sessions idle this long")
    maintenance.add_argument("--keep", type=_count, metavar="N", help="protect the N most recent dated sessions")
    maintenance.add_argument("--apply", action="store_true", help="apply the plan after making a backup")
    maintenance.add_argument("--delete-transcripts", action="store_true", help="also back up and delete matching exports")
    maintenance.add_argument("--vacuum", action="store_true", help="vacuum after applying, before truncating the WAL")
    _maintenance_options(maintenance)
    stats = commands.add_parser("stats", help="report Devin SQLite file sizes")
    stats.add_argument("--json", action="store_true")
    recovery = commands.add_parser("restore", help="restore sessions.db from a backup directory or SQLite file")
    recovery.add_argument("backup", type=Path)
    _maintenance_options(recovery)
    for subcommand in (build, search, show, listing, maintenance, stats, recovery):
        _paths(subcommand, subcommand=True)
    return root


def _safe(value):
    return "".join(ch if ch in "\n\t" or ch.isprintable() else repr(ch)[1:-1] for ch in str(value))


def _warn(message):
    print(_safe(f"Warning: {message}"), file=sys.stderr)


def _notify(message):
    print(_safe(message), flush=True)


def _date(value):
    if value is not None:
        try:
            return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")
        except (ValueError, OSError, OverflowError):
            pass
    return "-"


def _display(rows, action, as_json):
    if as_json:
        print(json.dumps([dict(row) for row in rows]))
        return
    for row in rows:
        label = f"[{row['agent']}] {row['session']}  {_date(row['time'])}"
        if action == "sessions":
            _notify(f"{label}  {row['title']}  {row['branch']}  {row['cwd']}  ({row['records']} records)")
        else:
            _notify(f"{label}  {row['branch']}  {row['cwd']}  {row['title']}\n  {row['source']}")
            if row["command"]:
                _notify("  Command: " + row["command"].replace("\n", "\n  Command: "))
            if row["text"]:
                body = row["text"] if action == "show" else row["text"][:350]
                _notify("  " + body.replace("\n", "\n  ") + ("…" if len(body) < len(row["text"]) else ""))


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="backslashreplace")
    cli = parser()
    args = cli.parse_args(argv)
    since = None
    if args.action == "search" and args.since is not None:
        since = timestamp(args.since)
        if since is None:
            cli.error("--since expects ISO 8601 or Unix seconds")
    if args.action == "prune" and args.older_than is None and args.keep is None:
        cli.error("prune needs --older-than or --keep")
    if args.action in {"prune", "restore"} and args.backup_dir:
        args.backup_dir = args.backup_dir.expanduser()
    devin, database, claude, cache = locations(args)
    try:
        if args.action == "index":
            count, method = index.rebuild(cache, devin, database, claude, _warn)
            _notify(f"Indexed {count} record(s) using {method}: {cache}")
        elif args.action == "prune":
            prune(database, devin / "transcripts", args, _notify, _warn)
        elif args.action == "restore":
            restore(database, devin / "transcripts", args, _notify, _warn)
        elif args.action == "stats":
            file_sizes = sizes(database)
            if args.json:
                print(json.dumps({"database": str(database), **file_sizes}))
            else:
                _notify(str(database))
                _notify("Database: {db_bytes:,} bytes\nWAL: {wal_bytes:,} bytes\nSHM: {shm_bytes:,} bytes"
                        .format(**file_sizes))
        else:
            if not cache.is_file():
                raise ValueError(f"no search index at {cache}; run index first")
            with closing(connect(cache, timeout=1)) as conn:
                index.verify(conn)
                if args.action == "search":
                    rows = index.search(conn, args, since)
                elif args.action == "sessions":
                    rows = index.sessions(conn, args.agent)
                else:
                    rows = index.show(conn, args.session, args.agent)
                _display(rows, args.action, args.json)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(_safe(f"Error: {exc}"), file=sys.stderr)
        return 1
    return 0
