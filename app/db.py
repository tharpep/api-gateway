"""The one PostgreSQL pool, the DSN normaliser and the Record-to-JSON helper."""

import decimal
import logging
import uuid
from collections.abc import Mapping
from datetime import date
from typing import Any

import asyncpg
from fastapi import HTTPException

from app.config import settings
from app.migrations import run_migrations

logger = logging.getLogger(__name__)

_ASYNC_SCHEME = "postgresql+asyncpg://"

_pool: asyncpg.Pool | None = None


def normalise_dsn(url: str) -> str:
    """Return url with the postgresql:// scheme asyncpg accepts."""
    if url.startswith(_ASYNC_SCHEME):
        return "postgresql://" + url.removeprefix(_ASYNC_SCHEME)
    return url


def row(rec: Mapping[str, Any]) -> dict[str, Any]:
    """Return a record as JSON-ready values: Decimal to float, dates to ISO strings, UUID to str."""
    out: dict[str, Any] = {}
    for key, value in rec.items():
        if isinstance(value, decimal.Decimal):
            out[key] = float(value)
        elif isinstance(value, date):
            out[key] = value.isoformat()
        elif isinstance(value, uuid.UUID):
            out[key] = str(value)
        else:
            out[key] = value
    return out


async def init_pool() -> None:
    """Run pending migrations, then open the pool; a failure stops startup."""
    global _pool
    if not settings.database_url:
        logger.info("DATABASE_URL not set; skipping migrations and the database pool")
        return
    dsn = normalise_dsn(settings.database_url)
    await run_migrations(dsn)
    _pool = await asyncpg.create_pool(dsn=dsn, min_size=2, max_size=16)
    logger.info("Database pool ready")


def find_pool() -> asyncpg.Pool | None:
    """Return the pool, or None when no database is configured."""
    return _pool


def get_pool() -> asyncpg.Pool:
    """Return the pool, answering 503 when no database is configured."""
    if _pool is None:
        raise HTTPException(status_code=503, detail="Database not configured (DATABASE_URL)")
    return _pool


async def close_pool() -> None:
    """Close the pool on shutdown."""
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None
