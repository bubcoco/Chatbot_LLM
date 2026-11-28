import asyncio
import time
import uuid

import pytest
from psycopg_pool import PoolTimeout

from supportkit.core.tenancy.lock import (
    LOCK_KEY_SQL,
    ConversationBusy,
    conversation_lock,
    lock_key_text,
)
from supportkit.db import create_lock_pool


@pytest.fixture
async def shops(pool):
    created: list[str] = []

    def make() -> str:
        s = f"t-lock-{uuid.uuid4().hex[:8]}"
        created.append(s)
        return s

    try:
        yield make
    finally:
        async with pool.connection() as conn:
            await conn.execute("DELETE FROM conversations WHERE shop_id = ANY(%s)", (created,))


async def rows(pool, shop):
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT thread_id, mode, updated_at FROM conversations WHERE shop_id = %s", (shop,)
        )
        return await cur.fetchall()


async def test_row_created_while_held(database_url, pool, shops):
    shop = shops()
    async with (
        create_lock_pool(database_url, max_size=2) as lp,
        conversation_lock(lp, shop, "th-1"),
    ):
        got = await rows(pool, shop)
        assert [(r["thread_id"], r["mode"]) for r in got] == [("th-1", "bot")]


async def test_reacquire_keeps_single_row(database_url, pool, shops):
    shop = shops()
    async with create_lock_pool(database_url, max_size=2) as lp:
        async with conversation_lock(lp, shop, "th-1"):
            pass
        first = (await rows(pool, shop))[0]["updated_at"]
        async with conversation_lock(lp, shop, "th-1"):
            pass
        got = await rows(pool, shop)
        assert len(got) == 1
        assert got[0]["updated_at"] >= first


async def test_busy_across_pools_then_free(database_url, shops):
    shop = shops()
    async with (
        create_lock_pool(database_url, max_size=2) as a,
        create_lock_pool(database_url, max_size=2) as b,
    ):
        async with conversation_lock(a, shop, "th-1"):
            t0 = time.monotonic()
            with pytest.raises(ConversationBusy):
                async with conversation_lock(b, shop, "th-1", wait_seconds=0.3):
                    pytest.fail("must not acquire")
            assert 0.25 <= time.monotonic() - t0 <= 2
        async with conversation_lock(b, shop, "th-1", wait_seconds=1):
            pass


async def test_second_waits_for_first(database_url, shops):
    shop = shops()
    events: list[tuple[str, str]] = []

    a_entered = asyncio.Event()

    async def worker(pool, name, wait_for, hold):
        # Deterministic ordering: B starts only once A holds the lock (a fixed sleep was flaky).
        if wait_for is not None:
            await wait_for.wait()
        async with conversation_lock(pool, shop, "th-1", wait_seconds=5):
            events.append(("enter", name))
            if name == "A":
                a_entered.set()
            await asyncio.sleep(hold)
            events.append(("exit", name))

    async with (
        create_lock_pool(database_url, max_size=2) as a,
        create_lock_pool(database_url, max_size=2) as b,
    ):
        await asyncio.gather(worker(a, "A", None, 0.3), worker(b, "B", a_entered, 0))
    assert events == [("enter", "A"), ("exit", "A"), ("enter", "B"), ("exit", "B")]


async def test_other_thread_not_blocked(database_url, shops):
    shop = shops()
    async with (
        create_lock_pool(database_url, max_size=2) as a,
        create_lock_pool(database_url, max_size=2) as b,
        conversation_lock(a, shop, "th-1"),
        conversation_lock(b, shop, "th-2", wait_seconds=0.3),
    ):
        pass


async def test_other_shop_not_blocked(database_url, shops):
    shop_a, shop_b = shops(), shops()
    async with (
        create_lock_pool(database_url, max_size=2) as a,
        create_lock_pool(database_url, max_size=2) as b,
        conversation_lock(a, shop_a, "same"),
        conversation_lock(b, shop_b, "same", wait_seconds=0.3),
    ):
        pass


async def test_released_after_exception(database_url, shops):
    shop = shops()
    async with create_lock_pool(database_url, max_size=2) as lp:
        with pytest.raises(RuntimeError):
            async with conversation_lock(lp, shop, "th-1"):
                raise RuntimeError("boom")
        async with conversation_lock(lp, shop, "th-1", wait_seconds=0.3):
            pass


async def test_released_after_cancellation(database_url, shops):
    shop = shops()
    async with create_lock_pool(database_url, max_size=2) as lp:
        entered = asyncio.Event()

        async def holder():
            async with conversation_lock(lp, shop, "th-1"):
                entered.set()
                await asyncio.sleep(30)

        task = asyncio.create_task(holder())
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with conversation_lock(lp, shop, "th-1", wait_seconds=0.5):
            pass


async def test_pool_reset_releases_leaked_lock(database_url, shops):
    shop = shops()
    async with create_lock_pool(database_url, max_size=1) as lp:
        async with lp.connection() as conn:
            await conn.execute(
                f"SELECT pg_advisory_lock({LOCK_KEY_SQL})", (lock_key_text(shop, "th-1"),)
            )
        async with conversation_lock(lp, shop, "th-1", wait_seconds=0.3):
            pass


async def test_invalid_arguments(database_url, pool, shops):
    shop = shops()
    async with create_lock_pool(database_url, max_size=2) as lp:
        for s, t in (("Bad Shop", "t"), (shop, ""), (shop, "x" * 257), (shop, None)):
            with pytest.raises(ValueError):
                async with conversation_lock(lp, s, t):
                    pytest.fail("must not acquire")
    assert await rows(pool, shop) == []


async def test_lock_timeout_does_not_leak(database_url, shops):
    shop = shops()
    async with (
        create_lock_pool(database_url, max_size=1) as a,
        create_lock_pool(database_url, max_size=1) as b,
    ):
        async with conversation_lock(a, shop, "th-1"):
            with pytest.raises(ConversationBusy):
                async with conversation_lock(b, shop, "th-1", wait_seconds=0.2):
                    pass
        async with b.connection() as conn:
            cur = await conn.execute("SHOW lock_timeout")
            assert (await cur.fetchone())["lock_timeout"] == "0"


async def test_exhausted_lock_pool_times_out(database_url, shops):
    shop = shops()
    lp = create_lock_pool(database_url, max_size=1)
    lp.timeout = 0.3
    async with lp, conversation_lock(lp, shop, "th-1"):
        with pytest.raises(PoolTimeout):
            async with conversation_lock(lp, shop, "th-2"):
                pass


async def test_no_advisory_lock_left_on_pool_connection(database_url, shops):
    shop = shops()
    async with create_lock_pool(database_url, max_size=1) as lp:
        with pytest.raises(RuntimeError):
            async with conversation_lock(lp, shop, "th-1"):
                raise RuntimeError("boom")
        async with lp.connection() as conn:
            cur = await conn.execute(
                "SELECT count(*) AS n FROM pg_locks "
                "WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
            )
            assert (await cur.fetchone())["n"] == 0
