"""Shared async Postgres pool factory."""

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool


def create_pool(database_url: str, *, min_size: int = 1, max_size: int = 10) -> AsyncConnectionPool:
    """Unopened pool shared by repositories and AsyncPostgresSaver. Use `async with pool:`."""
    return AsyncConnectionPool(
        database_url,
        min_size=min_size,
        max_size=max_size,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    )


async def _release_all_locks(conn: psycopg.AsyncConnection) -> None:
    await conn.execute("SELECT pg_advisory_unlock_all()")


def create_lock_pool(database_url: str, *, max_size: int = 8) -> AsyncConnectionPool:
    """Unopened pool used ONLY for conversation locks. One connection is held per in-flight turn."""
    return AsyncConnectionPool(
        database_url,
        min_size=1,
        max_size=max_size,
        open=False,
        timeout=5.0,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        reset=_release_all_locks,
    )
