"""Thin async Postgres layer over psycopg 3. Raw SQL on purpose: the scheduling
queries (FOR UPDATE SKIP LOCKED, partial indexes, ON CONFLICT) are the heart of
the design and should be readable, not hidden behind an ORM.

`Db` (pool, one statement per call) and `Conn` (inside a transaction) expose the
same fetch/fetchrow/execute API, so services accept either."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Protocol

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

MIGRATIONS = Path(__file__).parent / "migrations"


class Q(Protocol):
    async def fetch(self, sql: str, params: Any = None) -> list[dict]: ...
    async def fetchrow(self, sql: str, params: Any = None) -> dict | None: ...
    async def execute(self, sql: str, params: Any = None) -> int: ...


class Conn:
    def __init__(self, conn: AsyncConnection):
        self._conn = conn

    async def fetch(self, sql: str, params: Any = None) -> list[dict]:
        cur = await self._conn.execute(sql, params)
        return await cur.fetchall() if cur.description else []

    async def fetchrow(self, sql: str, params: Any = None) -> dict | None:
        cur = await self._conn.execute(sql, params)
        return await cur.fetchone() if cur.description else None

    async def execute(self, sql: str, params: Any = None) -> int:
        cur = await self._conn.execute(sql, params)
        return cur.rowcount


class Db:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    @classmethod
    async def connect(cls, url: str, size: int = 10) -> "Db":
        pool = AsyncConnectionPool(url, min_size=1, max_size=size, open=False,
                                   kwargs={"row_factory": dict_row, "autocommit": True})
        await pool.open(wait=True)
        return cls(pool)

    @asynccontextmanager
    async def tx(self) -> AsyncIterator[Conn]:
        async with self.pool.connection() as conn:
            async with conn.transaction():
                yield Conn(conn)

    async def fetch(self, sql: str, params: Any = None) -> list[dict]:
        async with self.pool.connection() as conn:
            return await Conn(conn).fetch(sql, params)

    async def fetchrow(self, sql: str, params: Any = None) -> dict | None:
        async with self.pool.connection() as conn:
            return await Conn(conn).fetchrow(sql, params)

    async def execute(self, sql: str, params: Any = None) -> int:
        async with self.pool.connection() as conn:
            return await Conn(conn).execute(sql, params)

    async def close(self) -> None:
        await self.pool.close()


async def migrate(db: Db) -> list[str]:
    """Apply migrations/NNN_*.sql in order, once each. An advisory lock makes it
    safe when several containers start at the same time."""
    applied: list[str] = []
    async with db.tx() as q:
        await q.execute("SELECT pg_advisory_xact_lock(727274)")
        await q.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz DEFAULT now())")
        done = {r["name"] for r in await q.fetch("SELECT name FROM schema_migrations")}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.name in done:
                continue
            await q.execute(f.read_text())
            await q.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (f.name,))
            applied.append(f.name)
    return applied


if __name__ == "__main__":  # `python -m app.db` -> run migrations (compose `migrate` service)
    from app.config import Config

    async def main() -> None:
        db = await Db.connect(Config().database_url, size=1)
        print("applied:", await migrate(db) or "nothing (up to date)")
        await db.close()

    asyncio.run(main())
