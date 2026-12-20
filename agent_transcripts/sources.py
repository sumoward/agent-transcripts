from __future__ import annotations

import json
import math
import os
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


def locations(args):
    home = Path.home()
    xdg_data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    xdg_cache = Path(os.environ.get("XDG_CACHE_HOME") or home / ".cache")
    candidates = [xdg_data / "devin/cli"]
    if sys.platform == "win32":
        roaming = Path(os.environ.get("APPDATA") or home / "AppData/Roaming")
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local")
        candidates = [roaming / "devin/cli", local / "devin/cli", *candidates]
        xdg_cache = local
    elif sys.platform == "darwin":
        candidates.append(home / "Library/Application Support/devin/cli")
        if not os.environ.get("XDG_CACHE_HOME"):
            xdg_cache = home / "Library/Caches"
    default = next((p for p in candidates if (p / "sessions.db").is_file()), None)
    if default is None:
        default = next((p for p in candidates if (p / "transcripts").is_dir()), candidates[0])
    devin = Path(args.devin_dir or os.environ.get("AGX_DEVIN_DIR") or default).expanduser()
    database = args.devin_db or os.environ.get("DEVIN_SESSIONS_DB")
    if not database and os.environ.get("DEVIN_SESSIONS_DIR") and not (
        args.devin_dir or os.environ.get("AGX_DEVIN_DIR")
    ):
        database = Path(os.environ["DEVIN_SESSIONS_DIR"]).expanduser() / "sessions.db"
    database = Path(database).expanduser() if database else devin / "sessions.db"
    claude = Path(
        args.claude_dir
        or os.environ.get("AGX_CLAUDE_DIR")
        or Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude") / "projects"
    ).expanduser()
    cache = Path(
        args.index_db or os.environ.get("AGX_INDEX_DB")
        or xdg_cache / "agent-transcripts" / "index.sqlite3"
    ).expanduser()
    return devin, database, claude, cache


def connect(path, mode="ro", timeout=0):
    if mode != "rwc" and not path.is_file():
        raise FileNotFoundError(f"database not found: {path}")
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, timeout=timeout)
    conn.row_factory = sqlite3.Row
    return conn


def identifier(name):
    return '"' + name.replace('"', '""') + '"'


def tables(conn):
    return {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({identifier(table)})")}


def timestamp(value):
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        seconds = float(value)
        if abs(seconds) > 10_000_000_000:
            seconds /= 1000
        return seconds if math.isfinite(seconds) else None
    except (TypeError, ValueError, OverflowError):
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value.removesuffix("Z") + (
                "+00:00" if value.endswith("Z") else ""
            ))
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, OSError, OverflowError):
            return None


def string_field(item, *names):
    for key in names:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def walk(node):
    stack = [node]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            yield value
            stack.extend(reversed(tuple(value.values())))
        elif isinstance(value, list):
            stack.extend(reversed(value))


def extract(node, *, tool_output=False):
    texts, commands = [], []
    command_keys = {"command", "cmd", "shell_command", "shellCommand", "script"}
    text_keys = {"text", "content", "message", "prompt", "output", "stdout", "stderr", "result"}
    stack = [(node, tool_output, isinstance(node, str), False)]
    while stack:
        value, is_output, is_text, is_command = stack.pop()
        if isinstance(value, list):
            stack.extend((item, is_output, is_text, is_command) for item in reversed(value))
        elif isinstance(value, dict):
            is_output = is_output or value.get("type") == "tool_result" or value.get("role") == "tool"
            for key, item in reversed(tuple(value.items())):
                if key == "arguments" and isinstance(item, str):
                    try:
                        item = json.loads(item)
                    except (ValueError, RecursionError):
                        pass
                stack.append((
                    item, is_output or key in {"observation", "output", "result", "tool_call_update_json"},
                    key in text_keys, key in command_keys,
                ))
        elif isinstance(value, str) and value.strip() and (is_text or is_command):
            texts.append(value)
            if is_command and not is_output:
                commands.append(value)
    return "\n".join(dict.fromkeys(texts)), "\n".join(dict.fromkeys(commands))


@dataclass
class Entry:
    agent: str
    session: str
    source: str
    text: str = ""
    command: str = ""
    branch: str = ""
    cwd: str = ""
    title: str = ""
    time: float | None = None


def devin_id(document, fallback=""):
    # Message/event IDs are not session IDs.
    if isinstance(document, dict):
        sid = string_field(document, "session_id", "sessionId")
        for key in ("header", "session", "metadata"):
            header = document.get(key)
            if not sid and isinstance(header, dict):
                sid = string_field(header, "session_id", "sessionId", "id")
        if sid:
            return sid
    return fallback


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _entry(agent, session, source, record, metadata, *, session_summary=False):
    row = record if isinstance(record, dict) else {}
    text, command = extract(record, tool_output=isinstance(record, str))
    event_dates = ("timestamp", "created_at", "createdAt")
    metadata_dates = ("last_activity_at", "updated_at", *event_dates) if session_summary else (
        "created_at", "createdAt",
    )
    return Entry(
        agent, session, source, text, command,
        string_field(row, "gitBranch", "git_branch", "branch")
        or string_field(metadata, "gitBranch", "git_branch", "branch"),
        string_field(row, "cwd", "working_directory", "workingDirectory")
        or string_field(metadata, "cwd", "working_directory", "workingDirectory"),
        string_field(row, "title", "name") or string_field(metadata, "title", "name"),
        next((t for t in (
            timestamp(item.get(key))
            for item, keys in ((row, event_dates), (metadata, metadata_dates))
            for key in keys
        ) if t is not None), None),
    )


def _devin_records(document):
    if isinstance(document, list):
        yield from document
    elif isinstance(document, dict):
        content = next((document[key] for key in ("steps", "messages", "events", "turns", "transcript")
                        if isinstance(document.get(key), list)), None)
        yield from content if content is not None else [document]


def devin_entries(root, database, warn):
    metadata = {}
    if database.is_file():
        with closing(connect(database, timeout=1)) as conn:
            if "sessions" in tables(conn) and "id" in columns(conn, "sessions"):
                for row in conn.execute("SELECT * FROM sessions"):
                    sid = row["id"]
                    if isinstance(sid, (str, int)):
                        metadata[str(sid)] = dict(row)
                        yield _entry(
                            "devin", str(sid), str(database), {}, metadata[str(sid)], session_summary=True,
                        )
            else:
                warn(f"{database}: no recognizable sessions table; indexing files only")
            yield from _devin_messages(conn, database, metadata)
    transcripts = root / "transcripts"
    for path in sorted(transcripts.glob("*.json")):
        try:
            document = load_json(path)
            sid = devin_id(document, path.stem)
            session = metadata.get(sid, {})
            header = document if isinstance(document, dict) else {}
            fields = {**session, **header}
            for item in walk(document):
                for key in ("gitBranch", "git_branch", "branch", "cwd", "working_directory",
                            "workingDirectory", "title"):
                    if not fields.get(key) and isinstance(item.get(key), str):
                        fields[key] = item[key]
            for record in _devin_records(document):
                yield _entry("devin", sid, str(path), record, fields)
        except (OSError, ValueError, RecursionError) as exc:
            warn(f"{path}: skipped unreadable transcript ({type(exc).__name__})")


def _devin_messages(conn, database, metadata):
    available = tables(conn)
    for table in ("message_nodes", "messages", "tool_call_state", "prompt_history"):
        if table not in available:
            continue
        names = columns(conn, table)
        fields = [name for name in (
            "chat_message", "message_json", "content_json", "payload", "data", "content",
            "message", "text", "command", "tool_call_json", "tool_call_update_json",
        ) if name in names]
        if "session_id" not in names or not fields:
            continue
        extra = [name for name in ("created_at", "timestamp", "is_shell") if name in names]
        select = ", ".join(map(identifier, fields + extra))
        for row in conn.execute(f"SELECT session_id, {select} FROM {identifier(table)}"):
            record = {key: row[key] for key in extra}
            for key in fields:
                raw = row[key]
                if isinstance(raw, (str, bytes)):
                    try:
                        decoded = json.loads(raw)
                        record[key] = decoded if isinstance(decoded, (list, dict)) else raw
                    except (ValueError, RecursionError):
                        if isinstance(raw, str):
                            record[key] = raw
            if record.get("is_shell") and isinstance(record.get("content"), str):
                record["command"] = record.pop("content")
            sid = str(row["session_id"])
            yield _entry("devin", sid, str(database), record, metadata.get(sid, {}))


def claude_entries(root, warn):
    for path in sorted(root.rglob("*.jsonl")):
        malformed = 0
        sid = path.stem
        try:
            with path.open("rb") as stream:
                for number, line in enumerate(stream):
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line.decode("utf-8" if number else "utf-8-sig"))
                    except (ValueError, RecursionError):
                        malformed += 1
                        continue
                    if isinstance(row, dict):
                        sid = string_field(row, "sessionId", "session_id") or sid
                        yield _entry("claude", sid, str(path), row, {})
        except OSError as exc:
            warn(f"{path}: skipped unreadable transcript ({type(exc).__name__})")
        if malformed:
            warn(f"{path}: skipped {malformed} malformed JSONL line(s)")
