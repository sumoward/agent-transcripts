# Agent Transcripts

Find which local Devin CLI or Claude Code session ran a command, worked on a
branch, or mentioned a phrase. Separately, preview and apply a retention policy
to Devin's local session database. No agent authentication or network access
is needed to run this tool.

## Install

Requires Python 3.9+ and, for a Git URL, Git on your PATH.

**Windows PowerShell** (with [pipx](https://pipx.pypa.io/) installed):

```powershell
pipx install 'git+https://github.com/sumoward/agent-transcripts'
agent-transcripts index
agx search 'git switch' --agent claude --command
agx search --branch 'feature/my-change' --json
```

**WSL, Linux, or macOS**:

```bash
pipx install 'git+https://github.com/sumoward/agent-transcripts'
agx index
agx search 'git switch' --command
agx search --session 'session-id'
```

Alternatively use `python -m pip install 'git+https://github.com/sumoward/agent-transcripts'`
in an active virtual environment, or `python -m pip install .` from a
checkout. To try a PR before merge, install its Git ref by appending
`@<branch-or-commit>` to the Git URL.

## Search your sessions

```text
agx sessions [--agent devin|claude] [--json]
agx show SESSION_ID [--agent devin|claude] [--json]
agx search 'phrase' --session SESSION_ID --branch feature/lookup --cwd /work/repo
agx search --command 'git switch' --since 2025-06-01 --json
```

`index` rebuilds the local cache; run it again after new activity or pruning.
Search matches a literal substring in the same record across extracted text,
commands and metadata. `--command` alone selects records with recognized
command fields; provide a value to match within those fields. A command field
shows what was recorded as a tool input or shell prompt, not proof it ran or
succeeded. Session, branch and working-directory filters match recorded values
exactly. Branch filtering needs branch metadata; if it is absent, search by
branch name as free text instead. Search returns up to 50 records by default
(`--limit N` changes this). `--json` emits a JSON array with timestamps in Unix
seconds. Unknown formats may yield only partial results; malformed files or
Claude JSONL lines are reported and skipped.

FTS5 with the trigram tokenizer accelerates substring search when available;
short queries and SQLite builds without it use LIKE. The index and backups
can contain sensitive prompts, output and commands. They stay local, but do
not share them or check them into Git.

### Paths

| Data | Defaults | Overrides |
| --- | --- | --- |
| Devin exports | `<Devin CLI directory>/transcripts/*.json` | `--devin-dir`, `AGX_DEVIN_DIR` |
| Devin database | `<Devin CLI directory>/sessions.db` | `--devin-db`, `DEVIN_SESSIONS_DB`; otherwise Devin's `DEVIN_SESSIONS_DIR` when set and no explicit CLI directory is given |
| Claude projects | `~/.claude/projects/**/*.jsonl` | `--claude-dir`, `AGX_CLAUDE_DIR`, or `CLAUDE_CONFIG_DIR` (parent of `projects`) |
| Index | `agent-transcripts/index.sqlite3` in `$XDG_CACHE_HOME` or `~/.cache`; `%LOCALAPPDATA%` on Windows; `~/Library/Caches` on macOS unless XDG is set | `--index-db`, `AGX_INDEX_DB` |

Devin CLI data is looked up in `$XDG_DATA_HOME/devin/cli` (normally
`~/.local/share/devin/cli`), with additional probes at
`%APPDATA%\devin\cli` and `%LOCALAPPDATA%\devin\cli` on Windows and
`~/Library/Application Support/devin/cli` on macOS. If the agents are installed
in Windows but the tool runs in WSL, pass the actual Windows directories
under `/mnt/c/Users/...` to `index`. Apply maintenance from the OS that owns
the database rather than crossing the Windows/WSL filesystem boundary.

For custom paths in PowerShell, quote them:

```powershell
agx index --devin-dir "$env:APPDATA\devin\cli" --claude-dir "$HOME\.claude\projects"
```

## Prune Devin sessions

```text
agx stats
agx prune --older-than 90 --keep 25
agx prune --older-than 90 --keep 25 --apply
agx prune --older-than 90 --keep 25 --delete-transcripts --apply --vacuum
agx restore '<path printed after Backup:>'
```

- **Dry-run is the default.** `--older-than DAYS` selects sessions whose last
  activity is older than that age; `--keep N` protects the N newest dated
  sessions. When both are supplied, both conditions must permit deletion.
  Unrecognized activity dates are kept.
- **Exit Devin first**, including Desktop/ACP instances that use this database.
  The process check is best-effort. `--force` bypasses only that check, not
  SQLite locks. Do not use it to prune a running agent. The apply plan may
  differ from an earlier dry run if sessions changed.
- Before deleting any rows the tool prints and writes a timestamped backup
  under `agx-backups` beside the database (override with `--backup-dir`).
  DB changes are transactional, preserve triggers and enforce foreign keys.
  The tool aborts if the database's schema or SQLite capabilities prevent
  the delete. Current Devin session databases use an FTS5 feature requiring
  SQLite 3.43+ for pruning; if needed, use a newer Python build and check
  `python -c "import sqlite3; print(sqlite3.sqlite_version)"`.
- Exports are kept unless you opt into `--delete-transcripts`. Only readable
  JSON files with a matching session ID are selected (falling back to an
  exact filename stem when no ID is present). These are copied to the
  backup and removed only after the database transaction commits. Changed
  files are skipped and reported. Claude data is never pruned.
- Apply checkpoints and truncates the WAL. `--vacuum` can reclaim space in
  the main DB and needs additional free disk space. Checkpoint/VACUUM errors
  reported after the delete do not mean the DB deletion was undone.
- Restore replaces the DB contents and first backs up the current DB if it
  exists. Pass the entire backup directory to recover its exports too;
  existing exports are not overwritten. Run `agx index` afterward to refresh
  the cache. Rebuilding removes pruned records from search results, not
  necessarily from raw cache pages; delete the local index file and rebuild
  if you need to discard that copy.

See [wiki source](wiki/Home.md) for a usage walkthrough and safety notes.
This is an independent tool, not an official Devin CLI or Claude Code feature.

## Development

```text
python -m pip install ".[dev]"
ruff check .
python -m pytest -q
```
