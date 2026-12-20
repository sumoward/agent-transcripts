# Safety

Start with `agx stats` and preview a policy with
`agx prune --older-than 90 --keep 25`. No sessions or exports are deleted by a
preview. Review the plan, exit Devin (including any ACP hosts), make sure
there is space for a backup, then add `--apply` to run it.

Keep the backup path printed before deletion. If you opted into
`--delete-transcripts`, that directory contains copies of the matched
exports. If any export changes after backup it is kept live and reported.
`--force` never overrides a SQLite lock. `--vacuum` is optional and can need
substantial temporary disk space. A WAL checkpoint error after the delete
does not undo the committed prune.

With Devin stopped, run `agx restore BACKUP_DIRECTORY` to restore the DB
and add back missing exports. A safety snapshot is taken of the current
DB first. Do not store transcript caches or backup directories in a public
repository; they may contain sensitive data.
