# AI Lessons Learned

- Use the vendor CLI to initialize a scratch database instead of inferring
  schema details from filenames. The current database includes dependent
  tables without foreign keys and an FTS5 index maintained by triggers.
- SQLite's Python API and its runtime feature set are separate. A search
  cache can use LIKE, but the pruner cannot bypass Devin's FTS5 triggers.
- An agent transcript can contain text that looks like a tool call. Mark
  recognized command inputs separately and do not treat matching output as
  evidence a command ran.
- Keeping file deletion outside the DB transaction requires explicit ordering:
  copy the selected exports first, commit the row deletion, and only then
  delete unchanged exports.
