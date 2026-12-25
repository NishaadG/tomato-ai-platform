"""The Postgres connection. One pool per running copy of the app."""
import asyncio
import json
import os
from pathlib import Path

import asyncpg

_pool: asyncpg.Pool | None = None
_lock: asyncio.Lock | None = None


async def _prepare(conn: asyncpg.Connection) -> None:
    if schema := os.environ.get("DB_SCHEMA"):  # the tests work in a schema of their own
        await conn.execute(f"set search_path to {schema}, public")
    for kind in ("json", "jsonb"):
        await conn.set_type_codec(kind, encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def _nothing(_: asyncpg.Connection) -> None:
    """We never change a connection's settings, so there is nothing to undo when it goes back. This saves a trip per query."""


async def pool() -> asyncpg.Pool:
    global _pool, _lock
    if _pool is None:
        _lock = _lock or asyncio.Lock()
        async with _lock:
            if _pool is None:
                url = os.environ["DATABASE_URL_UNPOOLED" if os.environ.get("DB_SCHEMA") else "DATABASE_URL"]
                _pool = await asyncpg.create_pool(url, min_size=1, max_size=30, init=_prepare, reset=_nothing,
                                                  max_inactive_connection_lifetime=60, command_timeout=15)
    return _pool


async def close() -> None:
    global _pool, _lock
    if _pool:
        await _pool.close()
    _pool = _lock = None


async def _do(what: str, sql: str, args: tuple):
    """One more try when the connection turned out to be dead, which happens after the app has slept."""
    try:
        return await getattr(await pool(), what)(sql, *args)
    except (asyncpg.PostgresConnectionError, asyncpg.InterfaceError, OSError):
        return await getattr(await pool(), what)(sql, *args)


async def rows(sql: str, *args) -> list[dict]:
    return [dict(r) for r in await _do("fetch", sql, args)]


async def row(sql: str, *args) -> dict | None:
    r = await _do("fetchrow", sql, args)
    return dict(r) if r else None


async def value(sql: str, *args):
    return await _do("fetchval", sql, args)


async def run(sql: str, *args) -> str:
    return await _do("execute", sql, args)


async def create_tables() -> None:
    await (await pool()).execute((Path(__file__).parent / "schema.sql").read_text(encoding="utf8"))
