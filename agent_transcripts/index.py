from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from dataclasses import astuple

from .sources import claude_entries, connect, devin_entries

APP_ID = 0x41475831
SEARCH_BODY = (
    "text || char(10) || command || char(10) || title || char(10) || "
    "branch || char(10) || cwd || char(10) || session"
)


def verify(conn):
    if conn.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
        raise ValueError("not an agent-transcripts index")


def _private_file(path):
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    os.close(fd)
    return True


def _safe_text(value):
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace").decode("utf-8").replace("\x00", " ")
    return value


def rebuild(path, devin_root, database, claude_root, warn):
    if path.resolve() == database.resolve():
        raise ValueError("the index cannot overwrite Devin's sessions.db")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    created = _private_file(path)
    try:
        with closing(connect(path, "rw", timeout=1)) as conn, conn:
            if not created:
                verify(conn)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(f"PRAGMA application_id = {APP_ID}")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS entries (
                       id INTEGER PRIMARY KEY, agent TEXT, session TEXT, source TEXT,
                       text TEXT, command TEXT, branch TEXT, cwd TEXT, title TEXT, time REAL
                   )"""
            )
            conn.execute("CREATE INDEX IF NOT EXISTS by_session ON entries(agent, session)")
            conn.execute("DELETE FROM entries")
            for entries in (devin_entries(devin_root, database, warn), claude_entries(claude_root, warn)):
                conn.executemany(
                    "INSERT INTO entries VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (tuple(map(_safe_text, astuple(entry))) for entry in entries),
                )
            search_mode = "FTS5 trigram"
            try:
                conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS search_text USING fts5(body, tokenize='trigram')")
                conn.execute("DELETE FROM search_text")
                conn.execute(
                    f"INSERT INTO search_text(rowid, body) SELECT id, {SEARCH_BODY} FROM entries"
                )
            except sqlite3.OperationalError as exc:
                if not _no_fts(exc):
                    raise
                search_mode = "LIKE"
            return conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0], search_mode
    except BaseException:
        if created:
            path.unlink(missing_ok=True)
        raise


def _no_fts(exc):
    return any(reason in str(exc) for reason in ("no such module: fts5", "no such tokenizer", "no such table: search_text"))


def _like(value):
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def search(conn, args, since):
    clauses, values = [], []
    for key in ("agent", "session", "branch", "cwd"):
        value = getattr(args, key)
        if value is not None:
            clauses.append(f"{key} = ?")
            values.append(value)
    if args.command is not None:
        if args.command:
            clauses.append("command LIKE ? ESCAPE '\\'")
            values.append(_like(args.command))
        else:
            clauses.append("command <> ''")
    if since is not None:
        clauses.append("time >= ?")
        values.append(since)
    filters = " AND ".join(clauses) if clauses else "1"
    prefix = "SELECT agent, session, source, text, command, branch, cwd, title, time FROM entries WHERE "
    order = " ORDER BY time DESC, id LIMIT ?"
    if not args.query:
        return conn.execute(prefix + filters + order, [*values, args.limit])
    if len(args.query) >= 3:
        try:
            phrase = '"' + args.query.replace('"', '""') + '"'
            return conn.execute(
                prefix + filters + " AND id IN (SELECT rowid FROM search_text WHERE body MATCH ?)" + order,
                [*values, phrase, args.limit],
            )
        except sqlite3.OperationalError as exc:
            if not _no_fts(exc):
                raise
    return conn.execute(
        prefix + filters + f" AND ({SEARCH_BODY}) LIKE ? ESCAPE '\\'" + order,
        [*values, _like(args.query), args.limit],
    )


def sessions(conn, agent):
    return conn.execute(
        """SELECT agent, session, MAX(title) AS title, MAX(cwd) AS cwd,
                  MAX(branch) AS branch, MAX(time) AS time, COUNT(*) AS records
           FROM entries WHERE (? IS NULL OR agent = ?)
           GROUP BY agent, session ORDER BY time DESC, agent, session""",
        (agent, agent),
    )


def show(conn, session, agent):
    return conn.execute(
        """SELECT agent, session, source, text, command, branch, cwd, title, time
           FROM entries WHERE session = ? AND (? IS NULL OR agent = ?)
           ORDER BY agent, time IS NULL, time, id""",
        (session, agent, agent),
    )
