"""Spec 07: verify_identity through the real graph, pool-backed loader and order tool (real Postgres)."""

import asyncio
import json
import logging
from collections.abc import Sequence
from uuid import uuid4

import psycopg
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from psycopg.rows import dict_row

from supportkit.core.graph.builder import build_support_graph
from supportkit.core.graph.state import thread_id_for
from supportkit.core.graph.turn import run_turn
from supportkit.core.llm.fake import ScriptedChatModel
from supportkit.core.tenancy import repositories
from supportkit.core.tenancy.context import ChannelUser
from supportkit.core.thai_text import normalize_order_no
from supportkit.core.tools.identity import IdentityPolicy, build_identity_tools
from supportkit.core.tools.orders import build_order_tools

FAILED = '{"verified": false}'
LOCKED = '{"verified": false, "reason": "too_many_attempts"}'
UNAVAILABLE = '{"error": "temporarily_unavailable"}'


def _calls(*calls: tuple[str, dict]) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {"name": n, "args": a, "id": f"c{uuid4().hex[:10]}", "type": "tool_call"}
            for n, a in calls
        ],
    )


def V(order_no: str, phone: str, **extra) -> AIMessage:
    return _calls(("verify_identity", {"order_no": order_no, "phone": phone, **extra}))


def G(order_no: str) -> AIMessage:
    return _calls(("get_order_status", {"order_no": order_no}))


def VG(order_no: str, phone: str) -> AIMessage:
    return _calls(
        ("verify_identity", {"order_no": order_no, "phone": phone}),
        ("get_order_status", {"order_no": order_no}),
    )


def OK() -> AIMessage:
    return AIMessage("ok")


class Harness:
    def __init__(self, pool, policy: IdentityPolicy | None = None):
        self.pool = pool
        self.policy = policy or IdentityPolicy()
        self.graph = None
        self.model = None

    def _start(self, script: list[AIMessage]) -> None:
        pool = self.pool

        async def load_identity(user: ChannelUser, scopes: Sequence[str]):
            async with pool.connection() as conn:
                return await repositories.load_verified_identity(conn, user, scopes)

        self.model = ScriptedChatModel(responses=script)
        self.graph = build_support_graph(
            self.model,
            [*build_order_tools(pool), *build_identity_tools(pool, self.policy)],
            InMemorySaver(),
            model_name="t",
            load_identity=load_identity,
        )

    async def turn(self, ctx, script: list[AIMessage], text: str = "x"):
        """Run one turn with `script` appended to the model's responses. Returns (result, state)."""
        if self.graph is None:
            self._start(script)
        else:
            self.model.responses.extend(script)
        result = await run_turn(self.graph, ctx, text)
        cfg = {"configurable": {"thread_id": thread_id_for(ctx)}}
        state = (await self.graph.aget_state(cfg)).values
        return result, state


def contents(result) -> list[str]:
    return [m.content for m in result.messages if isinstance(m, ToolMessage)]


def results(result) -> list[dict]:
    return [json.loads(c) for c in contents(result)]


async def fetch(pool, sql: str, params: tuple) -> list[dict]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql, params)
        return await cur.fetchall()


async def identity_rows(pool, ctx) -> list[dict]:
    return await fetch(
        pool,
        "SELECT customer_id, grant_scope, is_primary FROM customer_identities "
        "WHERE shop_id = %s AND channel = %s AND channel_user_id = %s ORDER BY customer_id",
        (ctx.shop_id, ctx.channel, ctx.channel_user_id),
    )


async def failure_rows(pool, ctx) -> list[dict]:
    return await fetch(
        pool,
        "SELECT order_no FROM verification_failures "
        "WHERE shop_id = %s AND channel = %s AND channel_user_id = %s ORDER BY failure_id",
        (ctx.shop_id, ctx.channel, ctx.channel_user_id),
    )


async def test_1_verify_then_lookup(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    r, state = await Harness(pool).turn(
        ctx, [V("BC-1042", "0812345678"), G("BC-1042"), OK()]
    )
    first, second = results(r)
    assert contents(r)[0] == '{"verified": true, "order_no": "BC-1042"}'
    assert list(first) == ["verified", "order_no"]  # case 25
    assert second["found"] is True and second["shipment"]["tracking_no"] == "TRACK-A-1042"
    assert state["verified_order_scopes"] == ["BC-1042"]
    assert state["verified_customer_id"] is None
    assert await identity_rows(pool, ctx) == [
        {"customer_id": "C-1", "grant_scope": "order", "is_primary": True}
    ]
    assert await failure_rows(pool, ctx) == []


@pytest.mark.parametrize(
    ("order", "phone"),
    [
        ("bc1042", "5678"),
        ("#BC-๑๐๔๒", "๕๖๗๘"),
        ("BC 1042", "+66812345678"),
        ("BC-1042", "812345678"),
        ("BC-1042", "081-234-5678"),
        ("BC-1050", "6789"),  # C-2, stored as +66 82 345 6789
    ],
)
async def test_2_3_formats_verify(pool, linked, two_shops, order, phone):
    ctx = await linked(two_shops.shop_a, None)
    r, _ = await Harness(pool).turn(ctx, [V(order, phone), OK()])
    [payload] = results(r)
    assert payload["verified"] is True
    assert payload["order_no"] == normalize_order_no(order)


FAIL_CASES = [
    ("BC-1042", "0000", "BC-1042"),
    ("BC-7777", "0812345678", "BC-7777"),
    ("BC-1042", "091-555-0201", "BC-1042"),
    ("x'; DROP TABLE orders;--", "5678", None),
    ("BC-1042", "abc", "BC-1042"),
    ("BC-1042", "12345", "BC-1042"),
    ("BC-1042", "", "BC-1042"),
]


@pytest.mark.parametrize(("order", "phone", "recorded"), FAIL_CASES)
async def test_4_failures_are_identical(pool, linked, two_shops, order, phone, recorded):
    ctx = await linked(two_shops.shop_a, None)
    r, state = await Harness(pool).turn(ctx, [V(order, phone), OK()])
    assert contents(r) == [FAILED]
    assert await identity_rows(pool, ctx) == []
    assert state["verified_order_scopes"] == []
    assert await failure_rows(pool, ctx) == [{"order_no": recorded}]
    [count] = await fetch(
        pool, "SELECT count(*) AS n FROM orders WHERE shop_id = %s", (two_shops.shop_a,)
    )
    assert count["n"] == 3


@pytest.mark.parametrize(
    ("order", "phone"),
    [("BC-1050", "6789"), ("BC-1043", "5678"), ("BC-1042", "0812345678")],
)
async def test_5_other_shop_is_a_plain_failure(pool, linked, two_shops, order, phone):
    ctx = await linked(two_shops.shop_b, None)
    r, state = await Harness(pool).turn(ctx, [V(order, phone), G("BC-1042"), OK()])
    assert contents(r)[0] == FAILED
    assert results(r)[1]["found"] is False
    assert not any("TRACK-" in c for c in contents(r))
    assert state["verified_order_scopes"] == []


async def test_6_shop_b_own_order(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_b, None)
    r, _ = await Harness(pool).turn(ctx, [V("BC-1042", "0201"), G("BC-1042"), OK()])
    first, second = results(r)
    assert first["verified"] is True
    assert second["found"] is True
    assert "TRACK-B-1042" in contents(r)[1] and "TRACK-A-1042" not in contents(r)[1]


async def _five_failures(h, ctx):
    for n in range(1, 6):
        r, _ = await h.turn(ctx, [V("BC-1042", f"000{n}"), OK()])
        assert contents(r) == [FAILED]


async def test_7_lockout_per_user(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    h = Harness(pool)
    await _five_failures(h, ctx)
    r, _ = await h.turn(ctx, [V("BC-1042", "5678"), G("BC-1042"), OK()])
    assert contents(r)[0] == LOCKED
    assert results(r)[1]["found"] is False
    assert len(await failure_rows(pool, ctx)) == 5
    assert await identity_rows(pool, ctx) == []


async def test_8_lockout_per_order(pool, linked, two_shops):
    h = Harness(pool)
    for _ in range(5):
        user = await linked(two_shops.shop_a, None)
        await h.turn(user, [V("BC-1042", "0000"), OK()])
    sixth = await linked(two_shops.shop_a, None)
    r, _ = await h.turn(sixth, [V("BC-1042", "5678"), OK()])
    assert contents(r) == [LOCKED]
    r, _ = await h.turn(sixth, [V("BC-1050", "6789"), OK()])
    assert results(r)[0]["verified"] is True


async def test_9_failures_expire(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    h = Harness(pool)
    await _five_failures(h, ctx)
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE verification_failures SET created_at = now() - interval '61 minutes' "
            "WHERE shop_id = %s",
            (two_shops.shop_a,),
        )
    r, _ = await h.turn(ctx, [V("BC-1042", "5678"), OK()])
    assert results(r)[0]["verified"] is True


async def test_10_fifth_attempt_still_allowed(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    h = Harness(pool)
    for n in range(1, 5):
        await h.turn(ctx, [V("BC-1042", f"000{n}"), OK()])
    r, _ = await h.turn(ctx, [V("BC-1042", "5678"), OK()])
    assert results(r)[0]["verified"] is True


async def test_11_custom_limit(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    h = Harness(pool, IdentityPolicy(max_failed_per_hour=2))
    await h.turn(ctx, [V("BC-1042", "0001"), OK()])
    await h.turn(ctx, [V("BC-1042", "0002"), OK()])
    r, _ = await h.turn(ctx, [V("BC-1042", "5678"), OK()])
    assert contents(r) == [LOCKED]


async def test_12_shared_phone_two_orders(pool, linked, two_shops):
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE customers SET phone = '0812345678' WHERE shop_id = %s AND customer_id = 'C-2'",
            (two_shops.shop_a,),
        )
    ctx = await linked(two_shops.shop_a, None)
    h = Harness(pool)
    r1, _ = await h.turn(ctx, [V("BC-1042", "5678"), G("BC-1042"), OK()])
    r2, state = await h.turn(ctx, [V("BC-1050", "5678"), G("BC-1050"), G("BC-1042"), OK()])
    assert [p.get("found") for p in results(r1)[1:]] == [True]
    assert [p.get("found") for p in results(r2)[1:]] == [True, True]
    rows = await identity_rows(pool, ctx)
    assert len(rows) == 2 and sum(r["is_primary"] for r in rows) == 1
    assert state["verified_order_scopes"] == ["BC-1042", "BC-1050"]


async def test_13_same_step_lookup_misses_then_hits(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    r, _ = await Harness(pool).turn(ctx, [VG("BC-1042", "5678"), G("BC-1042"), OK()])
    ps = results(r)
    assert ps[0]["verified"] is True
    assert ps[1]["found"] is False
    assert ps[2]["found"] is True


async def test_14_parallel_verifies_both_succeed(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    both = _calls(
        ("verify_identity", {"order_no": "BC-1042", "phone": "5678"}),
        ("verify_identity", {"order_no": "BC-1050", "phone": "6789"}),
    )
    r, state = await Harness(pool).turn(ctx, [both, OK()])
    assert [p["verified"] for p in results(r)] == [True, True]
    assert sorted(state["verified_order_scopes"]) == ["BC-1042", "BC-1050"]
    rows = await identity_rows(pool, ctx)
    assert len(rows) == 2 and sum(r["is_primary"] for r in rows) == 1


async def test_15_scope_persists_across_turns(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    h = Harness(pool)
    await h.turn(ctx, [V("BC-1042", "5678"), OK()])
    r, _ = await h.turn(ctx, [G("BC-1042"), OK()])
    assert results(r)[0]["found"] is True


async def test_16_revoked_link_prunes_scope(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    h = Harness(pool)
    await h.turn(ctx, [V("BC-1042", "5678"), OK()])
    async with pool.connection() as conn:
        await conn.execute(
            "DELETE FROM customer_identities WHERE shop_id = %s AND channel_user_id = %s",
            (ctx.shop_id, ctx.channel_user_id),
        )
    r, state = await h.turn(ctx, [G("BC-1042"), OK()])
    assert results(r)[0]["found"] is False
    assert state["verified_order_scopes"] == []


async def test_17_order_grant_does_not_widen(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    h = Harness(pool)
    await h.turn(ctx, [V("BC-1042", "5678"), OK()])
    r, _ = await h.turn(ctx, [G("BC-1043"), OK()])
    assert results(r)[0]["found"] is False


async def test_18_full_match_rejects_last4(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    r, _ = await Harness(pool, IdentityPolicy("account", "full")).turn(
        ctx, [V("BC-1042", "5678"), OK()]
    )
    assert contents(r) == [FAILED]
    assert len(await failure_rows(pool, ctx)) == 1


async def test_19_account_grant(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    r, state = await Harness(pool, IdentityPolicy("account", "full")).turn(
        ctx, [V("BC-1042", "081-234-5678"), G("BC-1043"), OK()]
    )
    ps = results(r)
    assert ps[0]["verified"] is True
    assert ps[1]["found"] is True and ps[1]["order_no"] == "BC-1043"
    assert state["verified_customer_id"] == "C-1"
    [row] = await identity_rows(pool, ctx)
    assert row["grant_scope"] == "account"


@pytest.mark.parametrize("phone", [None, "n/a"])
async def test_20_unusable_stored_phone(pool, linked, two_shops, phone):
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE customers SET phone = %s WHERE shop_id = %s AND customer_id = 'C-1'",
            (phone, two_shops.shop_a),
        )
    ctx = await linked(two_shops.shop_a, None)
    r, _ = await Harness(pool).turn(ctx, [V("BC-1042", "5678"), OK()])
    assert contents(r) == [FAILED]


async def test_21_extra_args_are_ignored(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    call = V("BC-1050", "0812345678", customer_id="C-2", shop_id=two_shops.shop_b)
    r, _ = await Harness(pool).turn(ctx, [call, OK()])
    assert contents(r) == [FAILED]


async def test_22_database_error_on_lookup(pool, linked, two_shops, monkeypatch):
    async def boom(*args, **kwargs):
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(repositories, "find_order_owner", boom)
    ctx = await linked(two_shops.shop_a, None)
    r, state = await Harness(pool).turn(ctx, [V("BC-1042", "5678"), OK()])
    assert contents(r) == [UNAVAILABLE]
    assert state["verified_order_scopes"] == []
    assert await failure_rows(pool, ctx) == []
    assert await identity_rows(pool, ctx) == []


async def test_23_database_error_on_link(pool, linked, two_shops, monkeypatch):
    async def boom(*args, **kwargs):
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(repositories, "link_identity", boom)
    ctx = await linked(two_shops.shop_a, None)
    r, state = await Harness(pool).turn(ctx, [V("BC-1042", "5678"), OK()])
    assert contents(r) == [UNAVAILABLE]
    assert state["verified_order_scopes"] == []
    assert await identity_rows(pool, ctx) == []


async def test_24_logs_carry_no_identifiers(pool, linked, two_shops, caplog):
    caplog.set_level(logging.INFO, logger="supportkit")
    ctx = await linked(two_shops.shop_a, None)
    h = Harness(pool)
    await h.turn(ctx, [V("BC-1042", "5678"), OK()])
    await h.turn(ctx, [V("BC-1042", "0000"), OK()])
    text = "\n".join(r.getMessage() + (r.exc_text or "") for r in caplog.records)
    assert "outcome=ok" in text and "outcome=failed" in text
    for secret in ("BC-1042", "5678", "0812345678", "C-1", ctx.channel_user_id):
        assert secret not in text


async def test_26_tool_message_metadata(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    call = V("BC-1042", "5678")
    r, _ = await Harness(pool).turn(ctx, [call, OK()])
    [msg] = [m for m in r.messages if isinstance(m, ToolMessage)]
    assert msg.name == "verify_identity"
    assert msg.tool_call_id == call.tool_calls[0]["id"]


async def test_concurrent_first_links_both_succeed(pool, linked, two_shops):
    """Two first links for one channel user race for is_primary; the loser retries as non-primary."""
    ctx = await linked(two_shops.shop_a, None)
    async with pool.connection() as conn1, pool.connection() as conn2:
        async with conn1.transaction():
            await repositories.link_identity(conn1, ctx.user, "C-1", "order")
            task = asyncio.create_task(
                repositories.link_identity(conn2, ctx.user, "C-2", "order")
            )
            await asyncio.sleep(0.5)
            assert not task.done()  # blocked on the uncommitted primary row
        await asyncio.wait_for(task, 10)
    rows = await identity_rows(pool, ctx)
    assert [r["customer_id"] for r in rows] == ["C-1", "C-2"]
    assert sum(r["is_primary"] for r in rows) == 1


async def test_concurrent_links_gather(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)

    async def link(customer: str) -> None:
        async with pool.connection() as conn:
            await repositories.link_identity(conn, ctx.user, customer, "order")

    await asyncio.gather(link("C-1"), link("C-2"))
    rows = await identity_rows(pool, ctx)
    assert len(rows) == 2 and sum(r["is_primary"] for r in rows) == 1
