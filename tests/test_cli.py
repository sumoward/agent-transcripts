import importlib
import io
import json
import os
import sqlite3
import stat
import sys
import time
from contextlib import closing

import pytest

from agent_transcripts.cli import main

maintenance = importlib.import_module("agent_transcripts.prune")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    devin = tmp_path / "Devin space"
    claude = tmp_path / "Claude space"
    database = devin / "sessions.db"
    cache = tmp_path / "index.db"
    transcripts = devin / "transcripts"
    transcripts.mkdir(parents=True)
    (claude / "project").mkdir(parents=True)
    monkeypatch.setenv("AGX_DEVIN_DIR", str(devin))
    monkeypatch.setenv("AGX_CLAUDE_DIR", str(claude))
    monkeypatch.setenv("AGX_INDEX_DB", str(cache))
    monkeypatch.delenv("DEVIN_SESSIONS_DB", raising=False)
    monkeypatch.setattr(maintenance, "_running", lambda: False)
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.executescript(
            """PRAGMA journal_mode=WAL;
               CREATE TABLE sessions (
                   id TEXT PRIMARY KEY, last_activity_at INTEGER, working_directory TEXT, title TEXT);
               CREATE TABLE message_nodes (
                   row_id INTEGER PRIMARY KEY, session_id TEXT REFERENCES sessions(id),
                   chat_message TEXT, created_at INTEGER);
               CREATE TABLE prompt_history (session_id TEXT, content TEXT, is_shell INTEGER);
               CREATE TABLE audit(id INTEGER);
               CREATE TRIGGER test_message_delete AFTER DELETE ON message_nodes
               BEGIN INSERT INTO audit VALUES(old.row_id); END;"""
        )
        now = time.time()
        conn.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?)", [
            ("old", int((now - 60 * 86400) * 1000), "/repo", "Old session"),
            ("new", int(now), "/repo", "Newest"),
            ("unknown", None, "/repo", "No timestamp"),
        ])
        conn.execute("INSERT INTO message_nodes VALUES (1, 'old', ?, ?)", (
            json.dumps({"role": "assistant", "content": "Text from Devin's SQLite store"}),
            int(now - 60 * 86400),
        ))
        conn.execute("INSERT INTO prompt_history VALUES ('old', 'git status', 1)")
    export = transcripts / "custom-name.json"
    export.write_text(json.dumps({
        "schema_version": "ATIF-v1.5",
        "session_id": "old",
        "git_branch": "feature/audit",
        "steps": [{"message": "Checking Git", "tool_calls": [
            {"function_name": "shell", "arguments": {"command": "git switch -c feature/audit"}}
        ]}],
    }), encoding="utf-8")
    (transcripts / "other.json").write_text('{"session_id":"new","steps":[]}', encoding="utf-8")
    (claude / "project" / "transcript.jsonl").write_text(
        "\n".join([
            json.dumps({
                "sessionId": "claude-session", "gitBranch": "feature/audit", "cwd": "/repo",
                "timestamp": "2025-06-13T01:02:03Z",
                "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "git switch feature/audit"}},
                    {"type": "tool_result", "content": [{"text": "A line in the output"}],
                     "command": "echo not-a-command"},
                ]},
            }),
            "{malformed-tail",
        ]), encoding="utf-8",
    )
    return database, export, cache


def contents(database):
    with closing(sqlite3.connect(database)) as conn:
        return (
            conn.execute("SELECT id FROM sessions ORDER BY id").fetchall(),
            conn.execute("SELECT session_id FROM prompt_history").fetchall(),
            conn.execute("SELECT id FROM audit").fetchall(),
        )


def test_cross_agent_search(workspace, capsys):
    assert main(["index"]) == 0
    output = capsys.readouterr()
    assert "malformed JSONL line(s)" in output.err
    assert main(["search", "feature/audit", "--branch", "feature/audit", "--cwd", "/repo",
                 "--command", "git switch", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {row["agent"] for row in rows} == {"devin", "claude"}
    assert main(["search", "--command", "not-a-command", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert main(["search", "SQLite", "--agent", "devin", "--session", "old", "--json"]) == 0
    assert [row["session"] for row in json.loads(capsys.readouterr().out)] == ["old"]
    assert main(["search", "Git", "--agent", "claude", "--since", "2025-07-01", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert main(["show", "old", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 4
    assert main(["sessions", "--agent", "claude", "--json"]) == 0
    assert [row["session"] for row in json.loads(capsys.readouterr().out)] == ["claude-session"]


def test_index_accepts_lone_surrogates_in_json(workspace, capsys):
    _, export, _ = workspace
    (export.parent / "surrogate.json").write_text(json.dumps({
        "session_id": "surrogate", "messages": [{"text": "before\ud800 auditable suffix"}],
    }), encoding="utf-8")
    assert main(["index"]) == 0
    capsys.readouterr()
    assert main(["search", "auditable suffix", "--json"]) == 0
    assert [row["session"] for row in json.loads(capsys.readouterr().out)] == ["surrogate"]


@pytest.mark.parametrize("query", ["quartz", "q"])
def test_search_matches_text_after_nul(workspace, capsys, query):
    _, export, _ = workspace
    (export.parent / "nul.json").write_text(json.dumps({
        "session_id": "nul", "messages": [{"text": "prefix\x00quartz"}],
    }), encoding="utf-8")
    assert main(["index"]) == 0
    capsys.readouterr()
    assert main(["search", query, "--session", "nul", "--json"]) == 0
    assert [row["text"] for row in json.loads(capsys.readouterr().out)] == ["prefix quartz"]


def test_index_skips_only_invalid_utf8_lines(workspace, tmp_path, capsys):
    path = tmp_path / "Claude space" / "new.jsonl"
    path.write_bytes(
        b'\xef\xbb\xbf{"sessionId":"before","text":"recoverable"}\n'
        b'{"sessionId":"invalid","text":"recoverable \xff"}\n'
        b'{"sessionId":"after","text":"recoverable"}\n'
    )
    assert main(["index"]) == 0
    assert f"{path}: skipped 1 malformed JSONL line(s)" in capsys.readouterr().err
    assert main(["search", "recoverable", "--agent", "claude", "--json"]) == 0
    assert {row["session"] for row in json.loads(capsys.readouterr().out)} == {"before", "after"}


def test_undated_devin_records_do_not_inherit_last_activity(workspace, capsys):
    database, _, _ = workspace
    started = 1_700_000_000
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("ALTER TABLE sessions ADD COLUMN created_at INTEGER")
        conn.execute("UPDATE sessions SET created_at = ? WHERE id = 'old'", (started,))
        conn.execute("INSERT INTO prompt_history VALUES ('new', 'undated prompt', 0)")
    assert main(["index"]) == 0
    capsys.readouterr()
    assert main(["search", "git status", "--json"]) == 0
    assert [row["time"] for row in json.loads(capsys.readouterr().out)] == [started]
    assert main(["search", "undated prompt", "--json"]) == 0
    assert [row["time"] for row in json.loads(capsys.readouterr().out)] == [None]
    assert main(["search", "undated prompt", "--since", str(started), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_legacy_output_encoding_escapes_unicode(workspace, tmp_path, monkeypatch):
    _, export, _ = workspace
    path = tmp_path / "Claude space" / "日本語.jsonl"
    path.write_text("{", encoding="utf-8")
    (export.parent / "unicode.json").write_text(json.dumps({
        "messages": [{"text": "unicode 日本語"}],
    }), encoding="utf-8")
    with (
        io.TextIOWrapper(io.BytesIO(), encoding="ascii") as stdout,
        io.TextIOWrapper(io.BytesIO(), encoding="ascii") as stderr,
        monkeypatch.context() as patch,
    ):
        patch.setattr(sys, "stdout", stdout)
        patch.setattr(sys, "stderr", stderr)
        assert main(["index"]) == 0
        assert main(["search", "unicode"]) == 0
        assert b"unicode \\u65e5" in stdout.buffer.getvalue()
        assert b"\\u65e5" in stderr.buffer.getvalue()


def test_search_without_fts(workspace, capsys, monkeypatch):
    from agent_transcripts import index

    class WithoutFTS(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith("CREATE VIRTUAL TABLE"):
                raise sqlite3.OperationalError("no such module: fts5")
            return super().execute(sql, *args)

    def no_fts(path, mode, timeout):
        conn = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode={mode}", uri=True, timeout=timeout,
            factory=WithoutFTS,
        )
        conn.row_factory = sqlite3.Row
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(index, "connect", no_fts)
        assert main(["index"]) == 0
    assert "using LIKE" in capsys.readouterr().out
    database, _, cache = workspace
    command = ["search", "--index-db", str(cache), "feature/audit", "--command", "--json"]
    assert main(command) == 0
    assert len(json.loads(capsys.readouterr().out)) == 2
    assert main(["index", "--index-db", str(database), "--devin-db", str(database)]) == 1
    assert len(contents(database)[0]) == 3


def test_dry_run_backup_prune_and_restore(workspace, capsys):
    database, export, _ = workspace
    before = contents(database)
    plan = ["prune", "--older-than", "30", "--keep", "1", "--delete-transcripts"]
    assert main(plan) == 0
    assert "Dry run: 1 session(s), 1 matching transcript file(s)." in capsys.readouterr().out
    backup_root = database.parent / "agx-backups"
    assert contents(database) == before
    assert export.exists() and not backup_root.exists()
    assert main([*plan, "--apply", "--vacuum"]) == 0
    output = capsys.readouterr().out
    assert "WAL checkpoint complete (TRUNCATE). Database vacuumed." in output
    assert not export.exists()
    assert (export.parent / "other.json").is_file()
    assert contents(database) == ([("new",), ("unknown",)], [], [(1,)])
    snapshot, = backup_root.iterdir()
    assert str(snapshot) in output
    assert contents(snapshot / "sessions.db") == before
    assert (snapshot / "transcripts" / export.name).is_file()
    assert main(["stats", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["wal_bytes"] == 0
    assert main(["restore", str(snapshot)]) == 0
    assert "Pre-restore backup:" in capsys.readouterr().out
    assert contents(database) == before
    assert export.read_bytes() == (snapshot / "transcripts" / export.name).read_bytes()


def test_apply_rejects_process_or_database_lock(workspace, capsys, monkeypatch):
    database, export, _ = workspace
    monkeypatch.setattr(maintenance, "_running", lambda: True)
    plan = ["prune", "--keep", "1", "--apply"]
    assert main(plan) == 1
    assert "Devin appears to be running" in capsys.readouterr().err
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert main([*plan, "--force"]) == 1
        assert "database is locked" in capsys.readouterr().err
    assert len(contents(database)[0]) == 3
    assert export.exists() and not (database.parent / "agx-backups").exists()


def test_unknown_foreign_key_rolls_back(workspace, capsys):
    database, export, _ = workspace
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("CREATE TABLE new_devin_table(sid TEXT REFERENCES sessions(id))")
        conn.execute("INSERT INTO new_devin_table VALUES ('old')")
    before = contents(database)
    assert main(["prune", "--keep", "1", "--delete-transcripts", "--apply"]) == 1
    output = capsys.readouterr()
    assert "Backup:" in output.out
    assert "FOREIGN KEY constraint failed" in output.err
    assert contents(database) == before
    assert export.is_file()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
def test_new_backup_and_restored_paths_are_private(workspace, tmp_path):
    _, export, _ = workspace
    backup_root = tmp_path / "private" / "backups"
    restored = tmp_path / "recover" / "devin"
    umask = os.umask(0)
    try:
        assert main(["prune", "--keep", "1", "--apply", "--delete-transcripts",
                     "--backup-dir", str(backup_root)]) == 0
        snapshot, = backup_root.iterdir()
        assert main(["restore", str(snapshot), "--devin-dir", str(restored)]) == 0
    finally:
        os.umask(umask)
    for root in (backup_root.parent, restored.parent):
        for path in (root, *root.rglob("*")):
            assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600), path
    assert (restored / "transcripts" / export.name).is_file()


@pytest.mark.skipif(os.name != "posix", reason="symlink creation may require Windows privileges")
def test_restore_through_dangling_database_symlink(workspace, tmp_path):
    database, _, _ = workspace
    before = contents(database)
    assert main(["prune", "--keep", "1", "--apply"]) == 0
    snapshot, = (database.parent / "agx-backups").iterdir()
    link = tmp_path / "sessions.db"
    target = tmp_path / "target" / "sessions.db"
    link.symlink_to(target)
    assert main(["restore", str(snapshot), "--devin-db", str(link)]) == 0
    assert link.is_symlink()
    assert contents(target) == before
