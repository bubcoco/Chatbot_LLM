"""Spec 04: get_order_status repository + tool on real Postgres."""

import json
import logging
import re

import psycopg
import pytest
from langchain_core.messages import AIMessage
from langgraph.graph import START, StateGraph
from langgraph.prebuilt import ToolNode

from supportkit.core.graph.state import SupportContext, SupportState
from supportkit.core.tenancy import repositories
from supportkit.core.tenancy.context import ChannelUser, TenantContext
from supportkit.core.tools.orders import build_order_tools

NOW = "2026-11-15T12:00:00+07:00"


async def call_tool(pool, ctx: SupportContext, args: dict, *, scopes=(), tools=None) -> str:
    tools = tools if tools is not None else build_order_tools(pool)
    builder = StateGraph(SupportState, context_schema=SupportContext)
    builder.add_node("tools", ToolNode(tools))
    builder.add_edge(START, "tools")
    graph = builder.compile()
    msg = AIMessage(
        content="",
        tool_calls=[{"name": "get_order_status", "args": args, "id": "c1", "type": "tool_call"}],
    )
    out = await graph.ainvoke(
        {"messages": [msg], "verified_order_scopes": list(scopes)}, context=ctx
    )
    return out["messages"][-1].content


def _not_found(order_no: str) -> str:
    return json.dumps({"found": False, "order_no": order_no}, ensure_ascii=False)


async def test_found_full_shape(pool, linked, two_shops):
    raw = await call_tool(pool, await linked(two_shops.shop_a, "C-1"), {"order_no": "BC-1042"})
    assert json.loads(raw) == {
        "found": True,
        "order_no": "BC-1042",
        "status": "shipped",
        "payment_status": "paid",
        "ordered_at": "2026-11-12",
        "total_thb": "1230.00",
        "item_count": 3,
        "shipment": {
            "carrier": "Kerry Express",
            "tracking_no": "TRACK-A-1042",
            "status": "in_transit",
            "shipped_at": "2026-11-13",
            "estimated_delivery_date": "2026-11-16",
            "delivered_at": None,
        },
        "as_of": "2026-11-15T12:00:00+07:00",
    }
    assert list(json.loads(raw)) == [
        "found", "order_no", "status", "payment_status", "ordered_at",
        "total_thb", "item_count", "shipment", "as_of",
    ]


async def test_lowercase_input_no_shipment(pool, linked, two_shops):
    raw = await call_tool(pool, await linked(two_shops.shop_a, "C-1"), {"order_no": "bc-1043"})
    data = json.loads(raw)
    assert data["found"] is True
    assert data["status"] == "pending_payment"
    assert data["shipment"] is None


async def test_other_customer_same_shop_not_found(pool, linked, two_shops):
    raw = await call_tool(pool, await linked(two_shops.shop_a, "C-1"), {"order_no": "BC-1050"})
    assert raw == _not_found("BC-1050")


async def test_nonexistent_not_found(pool, linked, two_shops):
    raw = await call_tool(pool, await linked(two_shops.shop_a, "C-1"), {"order_no": "BC-7777"})
    assert raw == _not_found("BC-7777")


async def test_not_yours_identical_to_nonexistent(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, "C-1")
    not_yours = await call_tool(pool, ctx, {"order_no": "BC-1050"})
    missing = await call_tool(pool, ctx, {"order_no": "BC-7777"})
    assert not_yours.replace("BC-1050", "X") == missing.replace("BC-7777", "X")


async def test_other_shop_same_order_no(pool, linked, two_shops):
    raw = await call_tool(pool, await linked(two_shops.shop_b, "C-1"), {"order_no": "BC-1042"})
    data = json.loads(raw)
    assert data["found"] is True
    assert data["total_thb"] == "3200.00"
    assert data["shipment"]["tracking_no"] == "TRACK-B-1042"
    assert "TRACK-A-1042" not in raw


async def test_order_exists_only_in_other_shop(pool, linked, two_shops):
    raw = await call_tool(pool, await linked(two_shops.shop_b, "C-1"), {"order_no": "BC-1050"})
    assert raw == _not_found("BC-1050")


async def test_unverified_user(pool, linked, two_shops):
    raw = await call_tool(pool, await linked(two_shops.shop_a, None), {"order_no": "BC-1042"})
    assert raw == _not_found("BC-1042")


async def test_llm_supplied_ids_ignored(pool, linked, two_shops):
    args = {"order_no": "BC-1042", "shop_id": two_shops.shop_b, "customer_id": "C-1"}
    raw = await call_tool(pool, await linked(two_shops.shop_a, "C-2"), args)
    assert json.loads(raw)["found"] is False
    assert "TRACK-A-1042" not in raw
    assert "TRACK-B-1042" not in raw


async def test_sql_injection_attempt(pool, linked, two_shops):
    raw = await call_tool(
        pool, await linked(two_shops.shop_a, "C-1"), {"order_no": "x'; DROP TABLE orders;--"}
    )
    assert json.loads(raw)["found"] is False
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT count(*) AS n FROM orders WHERE shop_id = %s", (two_shops.shop_a,)
        )
        assert (await cur.fetchone())["n"] == 3


async def test_schema_exposes_only_order_no(pool):
    tools = build_order_tools(pool)
    schema = tools[0].tool_call_schema.model_json_schema()
    assert list(schema["properties"]) == ["order_no"]
    text = json.dumps(schema)
    for banned in ("shop_id", "customer_id", "runtime"):
        assert banned not in text
    assert list(tools[0].args) == ["order_no"]


async def test_db_failure_returns_temporarily_unavailable(pool, linked, two_shops, monkeypatch):
    async def boom(*_a, **_k):
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(repositories, "get_order_status", boom)
    raw = await call_tool(pool, await linked(two_shops.shop_a, "C-1"), {"order_no": "BC-1042"})
    assert raw == '{"error": "temporarily_unavailable"}'



async def test_customer_exists_and_shop_has_customers(pool, linked, two_shops):
    async with pool.connection() as conn:
        assert await repositories.customer_exists(conn, TenantContext(two_shops.shop_a, "C-2"))
        assert not await repositories.customer_exists(conn, TenantContext(two_shops.shop_b, "C-2"))
        assert not await repositories.customer_exists(conn, TenantContext(two_shops.shop_a, None))
        assert await repositories.shop_has_customers(conn, two_shops.shop_a)
        assert not await repositories.shop_has_customers(conn, "t-none-x")


async def test_no_pii_in_response(pool, linked, two_shops):
    raw = await call_tool(pool, await linked(two_shops.shop_a, "C-1"), {"order_no": "BC-1042"})
    # Spec correction (approved by orchestrator): "C-1" is a substring of "BC-1042", so the
    # customer id is checked structurally on the parsed JSON instead of on the raw string.
    data = json.loads(raw)

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                yield "key", key
                yield from walk(value)
        elif isinstance(node, list):
            for value in node:
                yield from walk(value)
        else:
            yield "value", node

    banned_keys = {"customer_id", "shop_id", "full_name", "phone", "email", "order_id"}
    for kind, item in walk(data):
        if kind == "key":
            assert item not in banned_keys
        else:
            assert item not in ("C-1", two_shops.shop_a)
    for banned in ("full_name", "phone", two_shops.shop_a, "0812345678"):
        assert banned not in raw


@pytest.mark.parametrize("raw_no", ["", "  ", "ออเดอร์"])
async def test_malformed_never_queries(pool, linked, two_shops, monkeypatch, raw_no):
    async def boom(*_a, **_k):
        raise AssertionError("must not query")

    monkeypatch.setattr(repositories, "get_order_status", boom)
    raw = await call_tool(pool, await linked(two_shops.shop_a, "C-1"), {"order_no": raw_no})
    assert raw == json.dumps({"found": False, "order_no": raw_no.strip()[:32]}, ensure_ascii=False)


async def test_log_hygiene(pool, linked, two_shops, caplog):
    ctx = await linked(two_shops.shop_a, "C-1")
    messages: dict[str, str] = {}
    with caplog.at_level(logging.INFO, logger="supportkit"):
        for key, order_no in [
            ("found", "BC-1042"),
            ("not_yours", "BC-1050"),
            ("missing", "BC-7777"),
            ("malformed", "x'; DROP"),
        ]:
            caplog.clear()
            await call_tool(pool, ctx, {"order_no": order_no})
            messages[key] = " | ".join(r.getMessage() for r in caplog.records)
        assert all(messages.values())
    for msg in messages.values():
        for banned in ("BC-1042", "BC-1050", "BC-7777"):
            assert banned not in msg
        assert "customer" not in msg
        assert not re.search(r"\bC-1\b", msg)
    assert messages["not_yours"] == messages["missing"]




# ---- spec 06: authorization by link + scope -------------------------------------------------


def _nf(order_no: str) -> str:
    return _not_found(order_no)


async def test_order_grant_in_scope_found(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, "C-1", "order")
    raw = await call_tool(pool, ctx, {"order_no": "BC-1042"}, scopes=["BC-1042"])
    data = json.loads(raw)
    assert data["found"] is True
    assert data["shipment"]["tracking_no"] == "TRACK-A-1042"


async def test_order_grant_other_order_not_found(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, "C-1", "order")
    raw = await call_tool(pool, ctx, {"order_no": "BC-1043"}, scopes=["BC-1042"])
    assert raw == _nf("BC-1043")


async def test_order_grant_empty_scopes_not_found(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, "C-1", "order")
    raw = await call_tool(pool, ctx, {"order_no": "BC-1042"}, scopes=[])
    assert raw == _nf("BC-1042")


async def test_scope_for_other_customers_order_authorizes_nothing(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, "C-1", "order")
    raw = await call_tool(pool, ctx, {"order_no": "BC-1050"}, scopes=["BC-1050"])
    assert raw == _nf("BC-1050")


async def test_state_alone_authorizes_nothing(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    raw = await call_tool(pool, ctx, {"order_no": "BC-1042"}, scopes=["BC-1042"])
    assert raw == _nf("BC-1042")


async def test_scope_for_order_only_in_other_shop(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_b, "C-1", "order")
    raw = await call_tool(pool, ctx, {"order_no": "BC-1043"}, scopes=["BC-1043"])
    assert raw == _nf("BC-1043")


async def test_link_in_shop_a_does_not_open_shop_b(pool, linked, two_shops):
    ctx_a = await linked(two_shops.shop_a, "C-1", "account")
    ctx_b = SupportContext(two_shops.shop_b, "web", ctx_a.channel_user_id, NOW)
    raw = await call_tool(pool, ctx_b, {"order_no": "BC-1042"}, scopes=["BC-1042"])
    assert raw == _nf("BC-1042")
    assert "TRACK-" not in raw


async def test_two_order_links_both_readable(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, "C-1", "order")
    async with pool.connection() as conn:
        await repositories.link_identity(conn, ctx.user, "C-2", "order")
    scopes = ["BC-1042", "BC-1050"]
    for order_no in scopes:
        data = json.loads(await call_tool(pool, ctx, {"order_no": order_no}, scopes=scopes))
        assert data["found"] is True


async def test_other_channel_same_user_id_not_found(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, "C-1", "account")
    line = SupportContext(two_shops.shop_a, "line", ctx.channel_user_id, NOW)
    raw = await call_tool(pool, line, {"order_no": "BC-1042"})
    assert raw == _nf("BC-1042")


async def test_all_denials_byte_identical(pool, linked, two_shops):
    order_grant = await linked(two_shops.shop_a, "C-1", "order")
    unlinked = await linked(two_shops.shop_a, None)
    cases = [
        (order_grant, ["BC-1042"]),  # linked, but target not in scope (17)
        (order_grant, []),  # 18
        (order_grant, ["BC-1050"]),  # 19
        (unlinked, ["BC-1042"]),  # 20
    ]
    raws = []
    for ctx, scopes in cases:
        target = "BC-1043" if scopes == ["BC-1042"] else "BC-1050"
        if ctx is order_grant and scopes == []:
            target = "BC-1042"
        raw = await call_tool(pool, ctx, {"order_no": target}, scopes=scopes)
        raws.append(raw.replace(target, "X"))
    assert len(set(raws)) == 1
    assert raws[0] == _nf("X")


async def test_link_identity_first_is_primary(pool, two_shops):
    user = ChannelUser(two_shops.shop_a, "web", "u-link-1")
    async with pool.connection() as conn:
        await repositories.link_identity(conn, user, "C-1", "order")
        cur = await conn.execute(
            "SELECT is_primary, grant_scope FROM customer_identities WHERE shop_id = %s "
            "AND channel_user_id = %s",
            (user.shop_id, user.channel_user_id),
        )
        row = await cur.fetchone()
    assert row["is_primary"] is True and row["grant_scope"] == "order"


async def test_link_identity_second_not_primary(pool, two_shops):
    user = ChannelUser(two_shops.shop_a, "web", "u-link-2")
    async with pool.connection() as conn:
        await repositories.link_identity(conn, user, "C-1", "order")
        await repositories.link_identity(conn, user, "C-2", "order")
        cur = await conn.execute(
            "SELECT customer_id, is_primary FROM customer_identities WHERE shop_id = %s "
            "AND channel_user_id = %s ORDER BY customer_id",
            (user.shop_id, user.channel_user_id),
        )
        rows = await cur.fetchall()
    assert [(r["customer_id"], r["is_primary"]) for r in rows] == [("C-1", True), ("C-2", False)]


async def test_link_identity_never_downgrades(pool, two_shops):
    user = ChannelUser(two_shops.shop_a, "web", "u-link-3")
    sql = (
        "SELECT grant_scope, verified_at, is_primary FROM customer_identities "
        "WHERE shop_id = %s AND channel_user_id = %s"
    )
    async with pool.connection() as conn:
        await repositories.link_identity(conn, user, "C-1", "order")
        before = await (await conn.execute(sql, (user.shop_id, user.channel_user_id))).fetchall()
        await repositories.link_identity(conn, user, "C-1", "account")
        await repositories.link_identity(conn, user, "C-1", "order")
        after = await (await conn.execute(sql, (user.shop_id, user.channel_user_id))).fetchall()
    assert len(before) == len(after) == 1
    assert after[0]["grant_scope"] == "account"
    assert after[0]["verified_at"] >= before[0]["verified_at"]
    assert after[0]["is_primary"] is True


async def test_link_identity_cross_shop_customer_rejected(pool, two_shops):
    user = ChannelUser(two_shops.shop_b, "web", "u-link-4")
    async with pool.connection() as conn:
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            await repositories.link_identity(conn, user, "C-2", "order")  # C-2 only in shop A


async def test_load_identity_account_link(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, "C-1", "account")
    async with pool.connection() as conn:
        got = await repositories.load_verified_identity(conn, ctx.user, [])
    assert got == repositories.VerifiedIdentity("C-1", ())


async def test_load_identity_filters_and_dedups_scopes(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, "C-1", "order")
    async with pool.connection() as conn:
        got = await repositories.load_verified_identity(
            conn, ctx.user, ["BC-1042", "BC-1050", "BC-7777", "BC-1042"]
        )
    assert got == repositories.VerifiedIdentity(None, ("BC-1042",))


async def test_load_identity_prefers_primary_account_link(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, "C-2", "order")  # primary, order grant
    async with pool.connection() as conn:
        await repositories.link_identity(conn, ctx.user, "C-1", "account")  # not primary
        got = await repositories.load_verified_identity(conn, ctx.user, [])
    assert got.customer_id == "C-1"


async def test_load_identity_unlinked(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    async with pool.connection() as conn:
        got = await repositories.load_verified_identity(conn, ctx.user, ["BC-1042"])
    assert got == repositories.VerifiedIdentity(None, ())
