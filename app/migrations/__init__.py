"""Lightweight forward-only SQL migrations runner.

Discovers `NNN_name.sql` files in this package, applies any not already recorded
in the `gateway_schema_migrations` tracker table, and runs each migration inside
a transaction. Idempotent: safe to call on every app startup.
"""

import logging
import re
from pathlib import Path

import asyncpg

logger = logging.getLogger(__name__)

_MIGRATIONS_DIR = Path(__file__).parent

# The gateway keeps its own tracker because on GCP it shares a database with Sazed, whose
# `schema_migrations` already holds versions 001-041: any gateway version recorded there
# would count as applied and be skipped. Every migration must therefore be safe to replay,
# since databases that ran them under the old shared tracker run them again once.
_TRACKER = "gateway_schema_migrations"

_BOOTSTRAP_SQL = f"""
CREATE TABLE IF NOT EXISTS {_TRACKER} (
    version     INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

_FILENAME_RE = re.compile(r"^(\d{3})_([\w_]+)\.sql$")

# Serializes concurrent runs (two Cloud Run instances starting together) so one waits
# instead of both applying the same version. Distinct from Sazed's key (472819335) so the
# two services never wait on each other's startup.
_MIGRATION_LOCK_KEY = 581302447


def _discover() -> list[tuple[int, str, Path]]:
    out: list[tuple[int, str, Path]] = []
    for path in sorted(_MIGRATIONS_DIR.glob("*.sql")):
        m = _FILENAME_RE.match(path.name)
        if not m:
            logger.warning("Ignoring migration file with bad name: %s", path.name)
            continue
        out.append((int(m.group(1)), m.group(2), path))
    return out


async def run_migrations(dsn: str) -> None:
    """Apply any pending migrations.

    Connects with a one-shot asyncpg connection (not the app pool) so this can
    run before the pool exists and so the connection state is fully isolated.
    """
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("SELECT pg_advisory_lock($1)", _MIGRATION_LOCK_KEY)
        try:
            await conn.execute(_BOOTSTRAP_SQL)
            applied: set[int] = {
                r["version"] for r in await conn.fetch(f"SELECT version FROM {_TRACKER}")
            }
            pending = [m for m in _discover() if m[0] not in applied]
            if not pending:
                logger.info("Migrations up to date (%d applied)", len(applied))
                return
            for version, name, path in pending:
                sql = path.read_text()
                logger.info("Applying migration %03d: %s", version, name)
                async with conn.transaction():
                    await conn.execute(sql)
                    await conn.execute(
                        f"INSERT INTO {_TRACKER} (version, name) VALUES ($1, $2)",
                        version,
                        name,
                    )
            logger.info("Migrations complete (%d applied)", len(applied) + len(pending))
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", _MIGRATION_LOCK_KEY)
    finally:
        await conn.close()
