-- A figure Claude copied from an account linked through Plaid (Claude Personal Finance) gets
-- its own source kind, so the console can say where it came from. Dropping and re-adding the
-- check keeps this safe to replay.

ALTER TABLE balance_snapshots DROP CONSTRAINT IF EXISTS balance_snapshots_source_kind_check;
ALTER TABLE balance_snapshots ADD CONSTRAINT balance_snapshots_source_kind_check
    CHECK (source_kind IN (
        'entry', 'edit', 'screenshot', 'statement_email', 'due_email', 'balance_email', 'plaid'));
