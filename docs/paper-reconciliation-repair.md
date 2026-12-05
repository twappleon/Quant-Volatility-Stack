# Paper preview reconciliation repair

Preview only. The original simulator and strategy parameters are unchanged. This
does not place orders, connect a wallet, or infer winners from Coinbase or prices
alone.

- Before writing a settlement, require two closed official market records,
  matching condition and recorded Up/Down token IDs, exactly one explicit CLOB
  winner, and matching terminal Gamma outcomes. Explicit non-final UMA states
  are rejected. Move unresolved entries to the back so they do not starve later
  arrivals.
- Set `PAPER_JOURNAL_PATH` to an absolute filename on a writable persistent
  filesystem. Run one Uvicorn worker and one replica per ledger. A path on an
  ephemeral Render filesystem is not durable across replacements. Retain the
  SQLite database and its WAL together and use SQLite online backup for exports.
  This preview-only SQLite ledger starts a new session on an empty database.
- Do not replace the current Render Free instance to roll out this change:
  existing fills were recorded only in its memory and have no full supported
  export. Aggregate snapshots cannot reconstruct them. Use an isolated preview
  with verified persistent storage first; do not assume existing fills migrated.
- Reconciliation fixture test (no network):
  `cd backend && python -m unittest discover -s tests -p test_preview_reconciliation.py -v`.
  Three independent processes use the same SQLite file. The first simulates
  fills, the second settles after a backlog, and the third rebuilds the result.
  Two recorded public official resolutions are fixtures; order-book fills are
  synthetic and are not live strategy performance. Asserts auth, blocked
  mutation routes, unknown vs zero, `+$4.825`, `-$5.175` and net `-$0.35`.
