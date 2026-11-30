"""The finance connection pool and the row converter the finance routes share."""

import decimal
import uuid
from collections.abc import Mapping
from datetime import date
from typing import Any

import asyncpg
from fastapi import HTTPException

from app.config import settings

_pool: asyncpg.Pool | None = None


async def get_pool() -> asyncpg.Pool:
    """The shared pool; the tables come from the numbered migrations run at startup."""
    global _pool
    if _pool is None:
        if not settings.database_url:
            raise HTTPException(status_code=503, detail="Database not configured (DATABASE_URL)")
        dsn = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
        _pool = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=5)
    return _pool


def row(rec: Mapping[str, Any]) -> dict:
    """A record as JSON-ready values: Decimal to float, dates to ISO strings, UUIDs to str."""
    out = {}
    for k, v in rec.items():
        if isinstance(v, decimal.Decimal):
            out[k] = float(v)
        elif isinstance(v, date):
            out[k] = v.isoformat()
        elif isinstance(v, uuid.UUID):
            out[k] = str(v)
        else:
            out[k] = v
    return out
