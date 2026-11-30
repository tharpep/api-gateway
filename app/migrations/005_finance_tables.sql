-- The finance tables the router used to create at first use (its old `_SCHEMA_SQL`), now
-- a numbered migration. Every statement is guarded, so it replays safely on a database that
-- already has them.

CREATE TABLE IF NOT EXISTS subscriptions (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name        TEXT NOT NULL,
    amount      NUMERIC(10,2) NOT NULL,
    frequency   TEXT NOT NULL DEFAULT 'monthly',
    category    TEXT NOT NULL,
    active      BOOLEAN DEFAULT TRUE,
    notes       TEXT,
    created_at  TIMESTAMPTZ DEFAULT NOW()
);

-- Retired in slice 1 of p22-finance-build: nothing reads it. Never drop it without Pryce's
-- say-so, because it may hold his rows.
CREATE TABLE IF NOT EXISTS budget (
    category      TEXT PRIMARY KEY,
    monthly_limit NUMERIC(10,2) NOT NULL
);

CREATE TABLE IF NOT EXISTS income (
    id        UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    source    TEXT NOT NULL,
    amount    NUMERIC(10,2) NOT NULL,
    frequency TEXT NOT NULL DEFAULT 'monthly',
    active    BOOLEAN DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS transactions (
    id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    date       DATE NOT NULL,
    amount     NUMERIC(10,2) NOT NULL,
    merchant   TEXT,
    category   TEXT,
    notes      TEXT,
    source     TEXT DEFAULT 'manual',
    created_at TIMESTAMPTZ DEFAULT NOW()
);

ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS type TEXT NOT NULL DEFAULT 'subscription';
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS variable_amount BOOLEAN DEFAULT FALSE;
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS billing_day INTEGER;
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS next_billing_date DATE;
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT NOW();

ALTER TABLE income ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT NOW();
