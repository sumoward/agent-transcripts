from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .sources import (
    columns,
    connect,
    devin_id,
    identifier,
    load_json,
    tables,
    timestamp,
)

DEPENDENTS = (
    "message_nodes", "tool_call_state", "rendered_commits", "subagent_heads",
    "live_row_times", "prompt_history", "session_window_tools",
)
BUSY_CODES = (getattr(sqlite3, "SQLITE_BUSY", 5), getattr(sqlite3, "SQLITE_LOCKED", 6))


def _session_schema(conn):
    if "sessions" not in tables(conn) or not {"id", "last_activity_at"} <= columns(conn, "sessions"):
        raise ValueError("unrecognized Devin schema: need sessions(id, last_activity_at)")


def _running():
    command = (["tasklist", "/FO", "CSV", "/NH"] if sys.platform == "win32"
               else ["ps", "-A", "-o", "comm="])
    try:
        processes = subprocess.run(command, check=True, capture_output=True, text=True,
                                   errors="replace", timeout=5)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("could not check for Devin processes; stop Devin before using --force") from None
    for line in processes.stdout.splitlines():
        name = line.split('","', 1)[0].strip(' "')
        if Path(name).name.lower() in {"devin", "devin.exe"}:
            return True
    return False


def _require_stopped(force):
    if not force and _running():
        raise ValueError("Devin appears to be running. Exit Devin before applying changes.")


def _targets(conn, older_than, keep):
    _session_schema(conn)
    rows = [(row["id"], timestamp(row["last_activity_at"]))
            for row in conn.execute("SELECT id, last_activity_at FROM sessions")]
    if any(not isinstance(sid, (str, int)) for sid, _ in rows):
        raise ValueError("unrecognized Devin session identifier; refusing to prune")
    known = sorted(((sid, activity) for sid, activity in rows if activity is not None),
                   key=lambda pair: (-pair[1], str(pair[0])))
    cutoff = time.time() - older_than * 86400 if older_than is not None else None
    targets = [
        sid for sid, activity in known[keep or 0:] if cutoff is None or activity < cutoff
    ]
    return targets, len(rows) - len(known)


def _matching_files(transcripts, targets, warn):
    wanted = {str(sid) for sid in targets}
    if not wanted:
        return []
    matches = []
    for path in sorted(transcripts.glob("*.json")):
        if not path.is_file() or path.is_symlink():
            continue
        try:
            info = path.stat()
            if devin_id(load_json(path), path.stem) in wanted:
                matches.append((path, info))
        except (OSError, ValueError, RecursionError):
            warn(f"Skipped unreadable transcript: {path}")
    return matches


def _unchanged(path, info):
    try:
        current = path.stat()
    except FileNotFoundError:
        return False
    return (not path.is_symlink() and
            (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) ==
            (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))


def _private_directory(path):
    if not path.is_dir():
        if path.parent != path:
            _private_directory(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)


def _private_open(path):
    return open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600))


def _backup_copy(source, destination):
    _private_open(destination).close()
    with closing(connect(source)) as src, closing(connect(destination, "rw")) as dest:
        src.backup(dest, progress=_backup_progress)


def _backup_progress(status, remaining, total):
    if status in BUSY_CODES:
        raise ValueError("SQLite database is busy; close Devin and any other database readers/writers")


def _snapshot(database, backup_root, matches):
    _private_directory(backup_root)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = Path(tempfile.mkdtemp(prefix=f"{stamp}-", dir=backup_root))
    try:
        _backup_copy(database, directory / "sessions.db")
        if matches:
            transcript_backup = directory / "transcripts"
            transcript_backup.mkdir(mode=0o700)
            for path, info in matches:
                if not _unchanged(path, info):
                    raise ValueError(f"transcript changed during backup; no changes made: {path}")
                with _private_open(transcript_backup / path.name) as dest, path.open("rb") as src:
                    shutil.copyfileobj(src, dest)
                if not _unchanged(path, info):
                    raise ValueError(f"transcript changed during backup; no changes made: {path}")
    except BaseException:
        shutil.rmtree(directory)
        raise
    return directory


def _delete(conn, targets):
    conn.execute("CREATE TEMP TABLE prune_targets (id PRIMARY KEY)")
    conn.executemany("INSERT INTO prune_targets VALUES (?)", ((sid,) for sid in targets))
    available = tables(conn)
    for table in DEPENDENTS:
        if table in available:
            if "session_id" not in columns(conn, table):
                raise ValueError(f"unrecognized Devin schema: {table} is missing session_id")
            conn.execute(
                f"DELETE FROM {identifier(table)} WHERE session_id IN (SELECT id FROM prune_targets)"
            )
    cursor = conn.execute("DELETE FROM sessions WHERE id IN (SELECT id FROM prune_targets)")
    if cursor.rowcount != len(targets):
        raise ValueError("the number of deleted sessions differs from the plan; rolled back")


def _checkpoint(conn, vacuum, notify):
    if vacuum:
        conn.execute("VACUUM")
    busy, frames, written = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if busy:
        raise ValueError(f"WAL could not be truncated (busy, {written}/{frames} frames checkpointed)")
    notify("WAL checkpoint complete (TRUNCATE)." + (" Database vacuumed." if vacuum else ""))


def prune(database, transcripts, args, notify, warn):
    if args.apply:
        _require_stopped(args.force)
    mode = "rw" if args.apply else "ro"
    with closing(connect(database, mode)) as conn:
        if args.apply:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
        with conn:
            targets, unknown = _targets(conn, args.older_than, args.keep)
            matches = _matching_files(transcripts, targets, warn) if args.delete_transcripts else []
            notify(f"{'Apply' if args.apply else 'Dry run'}: {len(targets)} session(s), "
                   f"{len(matches)} matching transcript file(s).")
            if unknown:
                warn(f"Kept {unknown} session(s) with unrecognized activity dates.")
            for sid in targets:
                notify(f"  {sid!r}")
            for path, _ in matches:
                notify(f"  {str(path)!r}")
            if not args.apply:
                return
            if targets:
                directory = _snapshot(database, args.backup_dir or database.parent / "agx-backups", matches)
                notify(f"Backup: {directory}")
                _delete(conn, targets)
        notify(f"Deleted {len(targets)} session(s).")
        failures = 0
        for path, info in matches:
            try:
                if not _unchanged(path, info):
                    raise ValueError("changed since backup")
                path.unlink()
            except (OSError, ValueError) as exc:
                warn(f"Could not delete transcript {path}: {exc}")
                failures += 1
        _checkpoint(conn, args.vacuum, notify)
        if failures:
            raise ValueError(f"{failures} transcript file(s) not deleted; database changes were committed")


def restore(database, transcripts, args, notify, warn):
    _require_stopped(args.force)
    database = database.resolve()
    backup = args.backup.expanduser()
    source = backup / "sessions.db" if backup.is_dir() else backup
    if source.resolve() == database:
        raise ValueError("backup and live database must be different files")
    with closing(connect(source)) as src:
        _session_schema(src)
        if [row[0] for row in src.execute("PRAGMA quick_check")] != ["ok"]:
            raise ValueError("backup failed SQLite quick_check")
        if database.exists():
            with closing(connect(database, "rw")) as live:
                _session_schema(live)
                live.execute("BEGIN IMMEDIATE")
                safety = _snapshot(database, args.backup_dir or database.parent / "agx-backups", [])
                notify(f"Pre-restore backup: {safety}")
        else:
            _private_directory(database.parent)
            _private_open(database).close()
        with closing(connect(database, "rw")) as dest:
            src.backup(dest, progress=_backup_progress)
    notify(f"Restored database: {database}")
    if not backup.is_dir():
        return
    for path in sorted((backup / "transcripts").glob("*.json")):
        if not path.is_file() or path.is_symlink():
            continue
        _private_directory(transcripts)
        destination = transcripts / path.name
        try:
            dest = _private_open(destination)
        except FileExistsError:
            warn(f"Kept existing transcript: {destination}")
            continue
        try:
            with dest, path.open("rb") as src:
                shutil.copyfileobj(src, dest)
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
        notify(f"Restored transcript: {destination}")


def sizes(database):
    result = {}
    for key, suffix in (("db_bytes", ""), ("wal_bytes", "-wal"), ("shm_bytes", "-shm")):
        try:
            result[key] = database.with_name(database.name + suffix).stat().st_size
        except FileNotFoundError:
            if not suffix:
                raise
            result[key] = 0
    return result
