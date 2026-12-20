# Usage

Install with `pipx install 'git+https://github.com/sumoward/agent-transcripts'`
from PowerShell or WSL. If the project has not yet merged, append the PR's
Git ref to the URL. Both `agent-transcripts` and `agx` are the same command.

1. Run `agx index` to build the local cache.
2. Run `agx search 'git switch' --command` to find records with command fields.
3. Limit results with `--agent devin`, `--session ID`, `--branch NAME`,
   `--cwd PATH`, or `--since YYYY-MM-DD`.
4. Run `agx show ID` for the surrounding indexed records, or `agx sessions`
   for a grouped list. Add `--json` for machine-readable output.

If your agents use non-default paths, point `agx index --devin-dir PATH` at
the Devin CLI directory, and `--claude-dir PATH` at Claude's projects directory.
Rerun indexing after changing the files or their locations.
