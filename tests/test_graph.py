import json
import re
from uuid import uuid4

from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from supportkit.core.graph.builder import build_support_graph
from supportkit.core.graph.prompts import FALLBACK_REPLY
from supportkit.core.graph.state import (
    SupportContext,
    add_order_scopes,
    replace_value,
    thread_id_for,
)
from supportkit.core.graph.turn import get_history, run_turn
from supportkit.core.llm.fake import GREETING, RuleBasedFakeModel, ScriptedChatModel
from supportkit.core.tenancy.context import ChannelUser
from supportkit.core.tenancy.repositories import VerifiedIdentity

CTX = SupportContext("t-graph", "web", f"u-{uuid4().hex[:8]}", "2026-11-15T12:00:00+07:00")
TH1 = "ออเดอร์ BC-1042 ถึงไหนแล้วคะ"


def make_stub_tool(seen: list):
    @tool
    async def get_order_status(order_no: str, runtime: ToolRuntime[SupportContext]) -> str:
        """Stub."""
        seen.append((runtime.context.shop_id, order_no))
        return json.dumps(
            {
                "found": True,
                "order_no": order_no,
                "status": "shipped",
                "payment_status": "paid",
                "ordered_at": "2026-11-12",
                "total_thb": "1230.00",
                "item_count": 3,
                "shipment": {
                    "carrier": "Kerry Express",
                    "tracking_no": "KEX26111042TH",
                    "status": "in_transit",
                    "shipped_at": "2026-11-13",
                    "estimated_delivery_date": "2026-11-16",
                    "delivered_at": None,
                },
                "as_of": "2026-11-15T12:00:00+07:00",
            },
            ensure_ascii=False,
        )

    return get_order_status


def fresh_ctx() -> SupportContext:
    return SupportContext("t-graph", "web", f"u-{uuid4().hex[:8]}", CTX.now)


def graph_with(model, seen, saver=None, load_identity=None, tools=None):
    return build_support_graph(
        model,
        tools if tools is not None else [make_stub_tool(seen)],
        saver or InMemorySaver(),
        model_name="test-model",
        load_identity=load_identity,
    )


def cfg(ctx):
    return {"configurable": {"thread_id": thread_id_for(ctx)}}


def tc(order_no="BC-1", **extra):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "get_order_status",
                "args": {"order_no": order_no, **extra},
                "id": f"call_{uuid4().hex[:10]}",
                "type": "tool_call",
            }
        ],
    )


async def test_order_flow():
    seen: list = []
    ctx = fresh_ctx()
    g = graph_with(RuleBasedFakeModel(), seen)
    r = await run_turn(g, ctx, TH1)
    assert "KEX26111042TH" in r.reply and "BC-1042" in r.reply
    assert seen == [("t-graph", "BC-1042")]
    assert [type(m) for m in r.messages] == [AIMessage, ToolMessage, AIMessage]
    assert r.messages[0].tool_calls
    assert r.thread_id == f"t-graph:web:{ctx.channel_user_id}"
    assert re.fullmatch(r"[0-9a-f]{32}", r.turn_id)


async def test_followup_and_state():
    seen: list = []
    ctx = fresh_ctx()
    g = graph_with(RuleBasedFakeModel(), seen)
    r1 = await run_turn(g, ctx, TH1)
    snap = await g.aget_state(cfg(ctx))
    v = snap.values
    assert v["language"] == "th"
    assert v["tool_rounds"] == 1
    assert v["final_reply"] == v["draft_reply"]
    assert len(v["usage"]) == 2
    for e in v["usage"]:
        assert set(e) == {"node", "model", "input_tokens", "output_tokens"}
        assert e["model"] == "test-model"
    r2 = await run_turn(g, ctx, "แล้วเลขพัสดุล่ะคะ")
    assert "KEX26111042TH" in r2.reply
    assert len(seen) == 1
    assert r2.turn_id != r1.turn_id
    hist = await get_history(g, ctx)
    assert [h["role"] for h in hist] == ["user", "assistant", "user", "assistant"]
    assert all(h["text"] for h in hist)
    assert await get_history(g, fresh_ctx()) == []


async def test_english_greeting():
    seen: list = []
    ctx = fresh_ctx()
    g = graph_with(RuleBasedFakeModel(), seen)
    r = await run_turn(g, ctx, "hello")
    assert r.reply == GREETING["en"]
    assert seen == []
    v = (await g.aget_state(cfg(ctx))).values
    assert v["language"] == "en" and v["tool_rounds"] == 0


async def test_tool_round_limit():
    seen: list = []
    ctx = fresh_ctx()
    model = ScriptedChatModel(responses=[tc() for _ in range(6)])
    g = graph_with(model, seen)
    r = await run_turn(g, ctx, TH1)
    assert r.reply == FALLBACK_REPLY["th"]
    assert len(seen) == 4
    msgs = (await g.aget_state(cfg(ctx))).values["messages"]
    for i, m in enumerate(msgs):
        if isinstance(m, AIMessage) and m.tool_calls:
            assert isinstance(msgs[i + 1], ToolMessage)


async def test_empty_reply_fallback():
    ctx = fresh_ctx()
    g = graph_with(ScriptedChatModel(responses=[AIMessage(content="")]), [])
    r = await run_turn(g, ctx, TH1)
    assert r.reply == FALLBACK_REPLY["th"]
    g2 = graph_with(ScriptedChatModel(responses=[AIMessage(content="")]), [])
    r2 = await run_turn(g2, fresh_ctx(), "hello")
    assert r2.reply == FALLBACK_REPLY["en"]


async def test_content_blocks_flattened():
    msg = AIMessage(content=[{"type": "text", "text": "สวัสดีค่ะ"}])
    g = graph_with(ScriptedChatModel(responses=[msg]), [])
    r = await run_turn(g, fresh_ctx(), "สวัสดี")
    assert r.reply == "สวัสดีค่ะ"


async def test_system_prompt_not_leaking_or_stored():
    ctx = fresh_ctx()
    model = ScriptedChatModel(responses=[AIMessage("ok")])
    g = graph_with(model, [])
    await run_turn(g, ctx, "hello")
    first = model.calls[0][0]
    assert isinstance(first, SystemMessage)
    assert "2026-11-15T12:00:00+07:00" in first.content
    assert "Orders verified in this conversation: none" in first.content
    assert "Account verified: no" in first.content
    for secret in ("t-graph", "C-1", ctx.channel_user_id):
        assert secret not in first.content
    msgs = (await g.aget_state(cfg(ctx))).values["messages"]
    assert not any(isinstance(m, SystemMessage) for m in msgs)


async def test_threads_independent():
    c1, c2 = fresh_ctx(), fresh_ctx()
    g = graph_with(RuleBasedFakeModel(), [])
    await run_turn(g, c1, "hello")
    await run_turn(g, c2, TH1)
    h1, h2 = await get_history(g, c1), await get_history(g, c2)
    assert len(h1) == 2 and len(h2) == 2
    assert h1[0]["text"] == "hello" and h2[0]["text"] == TH1


def test_graph_nodes():
    g = graph_with(RuleBasedFakeModel(), [])
    ids = set(g.get_graph().nodes)
    assert ids == {"__start__", "prepare", "agent", "tools", "finalize", "__end__"}


async def test_llm_cannot_override_tenant_args():
    seen: list = []
    model = ScriptedChatModel(
        responses=[tc("BC-1", shop_id="evil", customer_id="C-9"), AIMessage("done")]
    )
    g = graph_with(model, seen)
    await run_turn(g, fresh_ctx(), "BC-1")
    assert seen == [("t-graph", "BC-1")]


POISON = {
    "verified_customer_id": "C-9",
    "verified_order_scopes": ["BC-1"],
}


def make_scope_tool():
    @tool
    async def get_order_status(order_no: str, runtime: ToolRuntime[SupportContext]) -> Command:
        """Stub that records a verified scope."""
        return Command(
            update={
                "verified_order_scopes": [order_no],
                "messages": [ToolMessage("{}", tool_call_id=runtime.tool_call_id)],
            }
        )

    return get_order_status


async def test_identity_cleared_without_loader():
    ctx = fresh_ctx()
    g = graph_with(ScriptedChatModel(responses=[AIMessage("ok")]), [])
    out = await g.ainvoke({"messages": [HumanMessage("hello")], **POISON}, cfg(ctx), context=ctx)
    assert out["verified_customer_id"] is None
    assert out["verified_order_scopes"] == []


async def test_prepare_overwrites_from_loader():
    ctx = fresh_ctx()
    calls: list = []

    async def loader(user, scopes):
        calls.append((user, list(scopes)))
        return VerifiedIdentity("C-1", ("BC-2",))

    g = graph_with(ScriptedChatModel(responses=[AIMessage("ok")]), [], load_identity=loader)
    out = await g.ainvoke({"messages": [HumanMessage("hello")], **POISON}, cfg(ctx), context=ctx)
    assert calls == [(ChannelUser("t-graph", "web", ctx.channel_user_id), ["BC-1"])]
    assert out["verified_customer_id"] == "C-1"
    assert out["verified_order_scopes"] == ["BC-2"]


async def test_scopes_persist_to_next_turn_through_loader():
    ctx = fresh_ctx()
    received: list = []

    async def loader(user, scopes):
        received.append(list(scopes))
        return VerifiedIdentity(None, tuple(scopes))

    model = ScriptedChatModel(responses=[tc("BC-7"), AIMessage("done"), AIMessage("again")])
    g = graph_with(model, [], load_identity=loader, tools=[make_scope_tool()])
    await run_turn(g, ctx, "BC-7")
    assert (await g.aget_state(cfg(ctx))).values["verified_order_scopes"] == ["BC-7"]
    await run_turn(g, ctx, "hello")
    assert received == [[], ["BC-7"]]


async def test_parallel_scope_writes_merge():
    ctx = fresh_ctx()
    both = AIMessage(
        content="",
        tool_calls=[
            {"name": "get_order_status", "args": {"order_no": n}, "id": f"c{n}", "type": "tool_call"}
            for n in ("BC-7", "BC-8")
        ],
    )

    async def loader(user, scopes):
        return VerifiedIdentity(None, tuple(scopes))

    g = graph_with(
        ScriptedChatModel(responses=[both, AIMessage("done")]),
        [],
        load_identity=loader,
        tools=[make_scope_tool()],
    )
    await run_turn(g, ctx, "go")
    assert (await g.aget_state(cfg(ctx))).values["verified_order_scopes"] == ["BC-7", "BC-8"]


def test_reducers():
    assert add_order_scopes(None, ["A"]) == ["A"]
    assert add_order_scopes(["A"], ["A", "B"]) == ["A", "B"]
    cur, upd = ["A"], ["A", "B"]
    add_order_scopes(cur, upd)
    assert cur == ["A"] and upd == ["A", "B"]
    assert replace_value("a", None) is None
    assert replace_value(None, "b") == "b"


async def test_run_turn_input_has_no_identity():
    g = graph_with(ScriptedChatModel(responses=[AIMessage("ok")]), [])
    captured: list = []
    original = g.ainvoke

    async def spy(inp, *a, **k):
        captured.append(inp)
        return await original(inp, *a, **k)

    g.ainvoke = spy  # type: ignore[method-assign]
    await run_turn(g, fresh_ctx(), "hello")
    assert [set(i) for i in captured] == [{"messages"}]


async def test_prompt_lists_scopes_added_by_a_tool():
    ctx = fresh_ctx()

    async def loader(user, scopes):
        return VerifiedIdentity(None, tuple(scopes))

    model = ScriptedChatModel(responses=[tc("BC-7"), AIMessage("done")])
    g = graph_with(model, [], load_identity=loader, tools=[make_scope_tool()])
    await run_turn(g, ctx, "go")
    assert "Orders verified in this conversation: none" in model.calls[0][0].content
    assert "Orders verified in this conversation: BC-7" in model.calls[1][0].content


async def test_digits_only_message_keeps_thai_language():
    ctx = fresh_ctx()
    g = graph_with(ScriptedChatModel(responses=[AIMessage("a"), AIMessage("b")]), [])
    await run_turn(g, ctx, "สวัสดีค่ะ")
    assert (await g.aget_state(cfg(ctx))).values["language"] == "th"
    await run_turn(g, ctx, "0812345678")
    assert (await g.aget_state(cfg(ctx))).values["language"] == "th"


async def test_digits_only_message_keeps_english_language():
    ctx = fresh_ctx()
    g = graph_with(ScriptedChatModel(responses=[AIMessage("a"), AIMessage("b")]), [])
    await run_turn(g, ctx, "hello there")
    await run_turn(g, ctx, "5678")
    assert (await g.aget_state(cfg(ctx))).values["language"] == "en"


async def test_digits_only_first_message_defaults_to_thai():
    ctx = fresh_ctx()
    g = graph_with(ScriptedChatModel(responses=[AIMessage("a")]), [])
    await run_turn(g, ctx, "5678")
    assert (await g.aget_state(cfg(ctx))).values["language"] == "th"
