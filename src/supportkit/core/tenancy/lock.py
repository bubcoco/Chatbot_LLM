"""Per-conversation mutual exclusion: a session-level advisory lock on a dedicated pool."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
from psycopg_pool import AsyncConnectionPool

from supportkit.core.tenancy.context import SHOP_ID_RE

logger = logging.getLogger(__name__)

LOCK_KEY_SQL = "hashtextextended(%s, 0)"


class ConversationBusy(Exception):
    """The conversation lock could not be acquired within the wait time."""


def lock_key_text(shop_id: str, thread_id: str) -> str:
    return f"conv:{shop_id}:{thread_id}"


@asynccontextmanager
async def conversation_lock(
    lock_pool: AsyncConnectionPool, shop_id: str, thread_id: str, *, wait_seconds: float = 30.0
) -> AsyncIterator[None]:
    """Hold the conversation lock for the block. Work inside must use the main pool."""
    if not isinstance(shop_id, str) or not SHOP_ID_RE.fullmatch(shop_id):
        raise ValueError("invalid shop_id")
    if not isinstance(thread_id, str) or not thread_id or len(thread_id) > 256:
        raise ValueError("invalid thread_id")
    async with lock_pool.connection() as conn:
        key = lock_key_text(shop_id, thread_id)
        try:
            async with conn.transaction():
                await conn.execute(
                    "SELECT set_config('lock_timeout', %s, true)",
                    (f"{int(wait_seconds * 1000)}ms",),
                )
                await conn.execute(f"SELECT pg_advisory_lock({LOCK_KEY_SQL})", (key,))
        except psycopg.errors.LockNotAvailable:
            logger.warning("conversation_busy shop_id=%s", shop_id)
            raise ConversationBusy(thread_id) from None
        try:
            await conn.execute(
                "INSERT INTO conversations (shop_id, thread_id) VALUES (%s, %s) "
                "ON CONFLICT (shop_id, thread_id) DO UPDATE SET updated_at = now()",
                (shop_id, thread_id),
            )
            yield
        finally:
            try:
                await conn.execute(f"SELECT pg_advisory_unlock({LOCK_KEY_SQL})", (key,))
            except psycopg.Error:
                await conn.close()
            except BaseException:
                # Cancelled mid-unlock: never hand a possibly-locked connection back to the pool.
                await conn.close()
                raise
