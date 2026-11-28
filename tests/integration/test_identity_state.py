"""Spec 06: identity revalidation through the real graph, pool-backed loader and order tool."""

import json
from collections.abc import Sequence

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

from supportkit.core.graph.builder import build_support_graph
from supportkit.core.graph.state import thread_id_for
from supportkit.core.graph.turn import run_turn
from supportkit.core.llm.fake import ScriptedChatModel
from supportkit.core.tenancy import repositories
from supportkit.core.tenancy.context import ChannelUser
from supportkit.core.tools.orders import build_order_tools


def _call(order_no: str, call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "get_order_status",
                "args": {"order_no": order_no},
                "id": call_id,
                "type": "tool_call",
            }
        ],
    )


def _graph(pool, responses):
    async def load_identity(user: ChannelUser, scopes: Sequence[str]):
        async with pool.connection() as conn:
            return await repositories.load_verified_identity(conn, user, scopes)

    return build_support_graph(
        ScriptedChatModel(responses=responses),
        build_order_tools(pool),
        InMemorySaver(),
        model_name="test-model",
        load_identity=load_identity,
    )


def _tool_results(messages) -> list[dict]:
    return [json.loads(m.content) for m in messages if isinstance(m, ToolMessage)]


def _cfg(ctx):
    return {"configurable": {"thread_id": thread_id_for(ctx)}, "recursion_limit": 25}


async def test_identity_revalidated_every_turn(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, "C-1", "account")
    g = _graph(
        pool,
        [_call("BC-1042", "c1"), AIMessage("one"), _call("BC-1042", "c2"), AIMessage("two")],
    )
    r1 = await run_turn(g, ctx, "BC-1042")
    assert _tool_results(r1.messages)[0]["found"] is True
    assert (await g.aget_state(_cfg(ctx))).values["verified_customer_id"] == "C-1"

    async with pool.connection() as conn:
        await conn.execute(
            "DELETE FROM customer_identities WHERE shop_id = %s AND channel_user_id = %s",
            (ctx.shop_id, ctx.channel_user_id),
        )
    r2 = await run_turn(g, ctx, "BC-1042")
    assert _tool_results(r2.messages)[0]["found"] is False
    assert (await g.aget_state(_cfg(ctx))).values["verified_customer_id"] is None


async def test_poisoned_scopes_are_pruned(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, "C-1", "order")
    g = _graph(
        pool,
        [_call("BC-1042", "c1"), _call("BC-1050", "c2"), AIMessage("done")],
    )
    out = await g.ainvoke(
        {
            "messages": [HumanMessage("hi")],
            "verified_order_scopes": ["BC-1042", "BC-1050"],
        },
        _cfg(ctx),
        context=ctx,
    )
    assert out["verified_order_scopes"] == ["BC-1042"]
    results = _tool_results(out["messages"])
    assert [r["found"] for r in results] == [True, False]


async def test_poisoned_identity_for_unlinked_user(pool, linked, two_shops):
    ctx = await linked(two_shops.shop_a, None)
    g = _graph(pool, [_call("BC-1042", "c1"), AIMessage("done")])
    out = await g.ainvoke(
        {
            "messages": [HumanMessage("hi")],
            "verified_customer_id": "C-1",
            "verified_order_scopes": ["BC-1042"],
        },
        _cfg(ctx),
        context=ctx,
    )
    assert _tool_results(out["messages"])[0]["found"] is False
    assert out["verified_customer_id"] is None
    assert out["verified_order_scopes"] == []
