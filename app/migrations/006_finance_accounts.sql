-- Accounts, append-only balance snapshots, recurring charges with dated due instances, and
-- dated money-in entries (p22-finance-build slice 1). Every statement is guarded, so it
-- replays safely. Real accounts are entered through the API after deploy, never here: the
-- repo is public.

CREATE TABLE IF NOT EXISTS accounts (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name                TEXT NOT NULL,
    ending              TEXT,
    institution         TEXT,
    -- "group" is reserved in SQL; the API calls this field `group`.
    account_group       TEXT NOT NULL
                        CHECK (account_group IN ('cash', 'investment', 'card', 'loan')),
    -- Cards and loans: a snapshot's value is the amount owed, and net worth subtracts it.
    owed                BOOLEAN NOT NULL DEFAULT FALSE,
    credit_limit        NUMERIC(12,2),
    statement_close_day INTEGER CHECK (statement_close_day BETWEEN 1 AND 31),
    statement_due_day   INTEGER CHECK (statement_due_day BETWEEN 1 AND 31),
    -- How often a figure is expected; an older figure reads as stale.
    feed_cadence_days   INTEGER CHECK (feed_cadence_days > 0),
    feed_note           TEXT,
    active              BOOLEAN NOT NULL DEFAULT TRUE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Append-only: a wrong figure is never updated or deleted. A correction sets `rejected_at`
-- and `superseded_by` on it and adds a new snapshot.
CREATE TABLE IF NOT EXISTS balance_snapshots (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    account_id    UUID NOT NULL REFERENCES accounts(id),
    value         NUMERIC(14,2) NOT NULL,
    as_of         DATE NOT NULL,
    source_kind   TEXT NOT NULL CHECK (source_kind IN (
                      'entry', 'edit', 'screenshot', 'statement_email', 'due_email',
                      'balance_email')),
    source_ref    TEXT,
    entered_by    TEXT NOT NULL DEFAULT 'pryce',
    confidence    TEXT,
    note          TEXT,
    superseded_by UUID REFERENCES balance_snapshots(id),
    rejected_at   TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- One snapshot per source document; hand entries carry no ref.
CREATE UNIQUE INDEX IF NOT EXISTS balance_snapshots_source_uq
    ON balance_snapshots (source_kind, source_ref) WHERE source_ref IS NOT NULL;
CREATE INDEX IF NOT EXISTS balance_snapshots_account_idx
    ON balance_snapshots (account_id, as_of);

-- The template of a charge that repeats. Dated amounts live on due_instances.
CREATE TABLE IF NOT EXISTS recurring_charges (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name        TEXT NOT NULL,
    amount      NUMERIC(10,2),
    approx      BOOLEAN NOT NULL DEFAULT FALSE,
    cadence     TEXT NOT NULL DEFAULT 'monthly'
                CHECK (cadence IN ('monthly', 'annual', 'weekly', 'biweekly')),
    billing_day INTEGER CHECK (billing_day BETWEEN 1 AND 31),
    -- One known date on the charge's schedule; it sets the phase for every cadence but a
    -- monthly one with a billing day.
    next_date   DATE,
    category    TEXT NOT NULL DEFAULT 'other',
    kind        TEXT NOT NULL DEFAULT 'subscription'
                CHECK (kind IN ('subscription', 'bill', 'loan')),
    account_id  UUID REFERENCES accounts(id),
    autopay     BOOLEAN NOT NULL DEFAULT FALSE,
    source      TEXT NOT NULL DEFAULT 'entry',
    notes       TEXT,
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- The old subscriptions become recurring charges, keeping their ids. ON CONFLICT keeps any
-- change made since, so a replay never overwrites Pryce's edits.
INSERT INTO recurring_charges (
    id, name, amount, approx, cadence, billing_day, next_date, category, kind, notes, active,
    created_at, updated_at
)
SELECT
    id,
    name,
    amount,
    COALESCE(variable_amount, FALSE),
    CASE WHEN frequency IN ('monthly', 'annual', 'weekly', 'biweekly') THEN frequency
         ELSE 'monthly' END,
    CASE WHEN billing_day BETWEEN 1 AND 31 THEN billing_day END,
    next_billing_date,
    category,
    CASE WHEN type = 'bill' THEN 'bill' ELSE 'subscription' END,
    notes,
    COALESCE(active, TRUE),
    COALESCE(created_at, NOW()),
    COALESCE(updated_at, NOW())
FROM subscriptions
ON CONFLICT (id) DO NOTHING;

-- One dated due: an occurrence of a recurring charge, or a one-off such as a card statement.
-- History, price changes and push dedupe hang on this row.
CREATE TABLE IF NOT EXISTS due_instances (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    charge_id         UUID REFERENCES recurring_charges(id),
    account_id        UUID REFERENCES accounts(id),
    name              TEXT NOT NULL,
    kind              TEXT NOT NULL DEFAULT 'charge'
                      CHECK (kind IN ('charge', 'statement', 'loan')),
    due_date          DATE NOT NULL,
    -- Null when the amount is not known yet, such as one only in an attachment.
    amount            NUMERIC(12,2),
    approx            BOOLEAN NOT NULL DEFAULT FALSE,
    statement_balance NUMERIC(12,2),
    minimum_due       NUMERIC(12,2),
    scheduled_amount  NUMERIC(12,2),
    scheduled_on      DATE,
    autopay           BOOLEAN NOT NULL DEFAULT FALSE,
    source_kind       TEXT NOT NULL DEFAULT 'schedule',
    source_ref        TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS due_instances_charge_date_uq
    ON due_instances (charge_id, due_date) WHERE charge_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS due_instances_source_uq
    ON due_instances (source_kind, source_ref) WHERE source_ref IS NOT NULL;
CREATE INDEX IF NOT EXISTS due_instances_date_idx ON due_instances (due_date);

-- Dated money in. The `income` table keeps the recurring sources.
CREATE TABLE IF NOT EXISTS money_in (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    received_on DATE NOT NULL,
    amount      NUMERIC(12,2) NOT NULL CHECK (amount > 0),
    label       TEXT NOT NULL,
    account_id  UUID REFERENCES accounts(id),
    source_kind TEXT NOT NULL DEFAULT 'entry',
    source_ref  TEXT,
    note        TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS money_in_source_uq
    ON money_in (source_kind, source_ref) WHERE source_ref IS NOT NULL;
CREATE INDEX IF NOT EXISTS money_in_received_idx ON money_in (received_on);
