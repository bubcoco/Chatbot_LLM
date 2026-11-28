import asyncio
import re
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest

from supportkit.api import chat
from supportkit.api.app import create_app
from supportkit.core.llm.fake import (
    VERIFY_FAILED,
    VERIFY_LOCKED,
    RuleBasedFakeModel,
    ScriptedChatModel,
    compose_order_reply,
)
from supportkit.core.tenancy.lock import conversation_lock
from supportkit.settings import Settings

ASK_1042 = "ออเดอร์ BC-1042 ถึงไหนแล้วคะ"
FOLLOW_UP = "แล้วเลขพัสดุล่ะคะ"
VERIFY_1042 = "ออเดอร์ BC-1042 เบอร์ 0812345678"


def H(shop, customer, session):
    h = {"X-Demo-Shop-Id": shop, "X-Demo-Session": session}
    if customer is not None:
        h["X-Demo-Customer-Id"] = customer
    return h


def G(shop, session):
    return H(shop, None, session)


def _app(database_url, model=None, *, preverify=True):
    return create_app(
        Settings(
            _env_file=None,
            database_url=database_url,
            supportkit_demo_mode=True,
            supportkit_demo_preverify=preverify,
            supportkit_model="fake:rules",
        ),
        model=model or RuleBasedFakeModel(),
    )


@asynccontextmanager
async def running(app):
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as c:
        yield c


class Env:
    def __init__(self, app, client):
        self.app = app
        self.client = client
        self.threads: list[str] = []

    async def chat(self, headers, message):
        r = await self.client.post("/chat", headers=headers, json={"message": message})
        if r.status_code == 200:
            self.threads.append(r.json()["thread_id"])
        return r


async def _delete_conversation(app, thread_id):
    async with app.state.runtime.pool.connection() as conn:
        await conn.execute("DELETE FROM conversations WHERE thread_id = %s", (thread_id,))


async def _make_env(database_url, preverify):
    app = _app(database_url, preverify=preverify)
    async with running(app) as client:
        e = Env(app, client)
        try:
            yield e
        finally:
            for t in set(e.threads):
                await app.state.runtime.checkpointer.adelete_thread(t)
                await _delete_conversation(app, t)


@pytest.fixture
async def env(database_url):
    async for e in _make_env(database_url, True):
        yield e


@pytest.fixture
async def env_guest(database_url):
    async for e in _make_env(database_url, False):
        yield e


def sess():
    return uuid4().hex[:16]


async def test_happy_path(env, two_shops):
    s = sess()
    r = await env.chat(H(two_shops.shop_a, "C-1", s), ASK_1042)
    assert r.status_code == 200
    body = r.json()
    assert "TRACK-A-1042" in body["reply"]
    assert body["thread_id"] == f"{two_shops.shop_a}:web:demo-C-1-{s}"
    assert re.fullmatch(r"[0-9a-f]{32}", body["turn_id"])


async def test_follow_up_remembers_order(env, two_shops):
    s = sess()
    h = H(two_shops.shop_a, "C-1", s)
    await env.chat(h, ASK_1042)
    r = await env.chat(h, FOLLOW_UP)
    assert r.status_code == 200
    assert "TRACK-A-1042" in r.json()["reply"]


async def test_restart_persists_history(database_url, two_shops):
    s = sess()
    h = H(two_shops.shop_a, "C-1", s)
    thread_id = f"{two_shops.shop_a}:web:demo-C-1-{s}"
    app1 = _app(database_url)
    async with running(app1) as c1:
        try:
            r = await c1.post("/chat", headers=h, json={"message": ASK_1042})
            assert r.status_code == 200
            assert r.json()["thread_id"] == thread_id
        except BaseException:
            await app1.state.runtime.checkpointer.adelete_thread(thread_id)
            await _delete_conversation(app1, thread_id)
            raise
    app2 = _app(database_url)
    async with running(app2) as c2:
        try:
            r = await c2.post("/chat", headers=h, json={"message": FOLLOW_UP})
            assert r.status_code == 200
            assert "TRACK-A-1042" in r.json()["reply"]
            hist = await c2.get("/chat/history", headers=h)
            assert hist.status_code == 200
            assert [m["role"] for m in hist.json()["messages"]] == [
                "user",
                "assistant",
                "user",
                "assistant",
            ]
        finally:
            await app2.state.runtime.checkpointer.adelete_thread(thread_id)
            await _delete_conversation(app2, thread_id)


async def test_other_customers_order_is_not_found(env, two_shops):
    r = await env.chat(H(two_shops.shop_a, "C-1", sess()), "ออเดอร์ BC-1050 ถึงไหนแล้วคะ")
    assert r.status_code == 200
    reply = r.json()["reply"]
    assert "TRACK-A-1050" not in reply
    assert "1830" not in reply
    assert reply == compose_order_reply({"found": False, "order_no": "BC-1050"}, "th")


async def test_same_order_no_other_shop(env, two_shops):
    r = await env.chat(H(two_shops.shop_b, "C-1", sess()), ASK_1042)
    reply = r.json()["reply"]
    assert "TRACK-B-1042" in reply
    assert "TRACK-A-1042" not in reply


async def test_order_only_in_other_shop(env, two_shops):
    r = await env.chat(H(two_shops.shop_b, "C-1", sess()), "ออเดอร์ BC-1050 ถึงไหนแล้วคะ")
    assert r.status_code == 200
    assert "TRACK-" not in r.json()["reply"]


async def test_guest_gets_no_order_data(env, two_shops):
    s = sess()
    r = await env.chat(H(two_shops.shop_a, None, s), ASK_1042)
    assert r.status_code == 200
    assert "TRACK-" not in r.json()["reply"]
    assert r.json()["thread_id"].endswith(f"demo-guest-{s}")


async def test_persona_switch_isolated(env, two_shops):
    s = sess()
    r1 = await env.chat(H(two_shops.shop_a, "C-1", s), ASK_1042)
    r2 = await env.chat(H(two_shops.shop_a, "C-2", s), FOLLOW_UP)
    assert r2.status_code == 200
    assert "TRACK-A-1042" not in r2.json()["reply"]
    assert r1.json()["thread_id"] != r2.json()["thread_id"]


async def test_extra_body_fields_rejected(env, two_shops):
    r = await env.client.post(
        "/chat",
        headers=H(two_shops.shop_a, "C-1", sess()),
        json={"message": "ออเดอร์ BC-1042", "customer_id": "C-2", "shop_id": two_shops.shop_b},
    )
    assert r.status_code == 422


async def test_bad_headers_400(env, two_shops):
    a = two_shops.shop_a
    s = sess()
    cases = [
        {"X-Demo-Shop-Id": a, "X-Demo-Customer-Id": "C-1"},  # missing session
        H(a, "C-1", "short"),
        H("Bad Shop", "C-1", s),
        H(a, "a b", s),
    ]
    for headers in cases:
        r = await env.client.post("/chat", headers=headers, json={"message": "hi"})
        assert r.status_code == 400, headers
        assert r.json() == {"detail": "invalid_demo_identity"}


async def test_unknown_identity_403(env, two_shops):
    s = sess()
    for headers in (
        H(two_shops.shop_a, "C-404", s),
        H("t-none-zzz", None, s),
        H(two_shops.shop_b, "C-2", s),
    ):
        r = await env.client.post("/chat", headers=headers, json={"message": "hi"})
        assert r.status_code == 403, headers
        assert r.json() == {"detail": "unknown_demo_identity"}


async def test_bad_body_422(env, two_shops):
    h = H(two_shops.shop_a, "C-1", sess())
    for body in ({"message": ""}, {"message": "   "}, {"message": "x" * 2001}, {}):
        r = await env.client.post("/chat", headers=h, json=body)
        assert r.status_code == 422, body


async def test_history_empty_for_new_session(env, two_shops):
    r = await env.client.get("/chat/history", headers=H(two_shops.shop_a, "C-1", sess()))
    assert r.status_code == 200
    assert r.json()["messages"] == []


async def test_agent_failure_502(database_url, two_shops):
    app = _app(database_url, model=ScriptedChatModel(responses=[]))
    s = sess()
    async with running(app) as c:
        try:
            msg = "ข้อความลับ-secret-marker"
            r = await c.post("/chat", headers=H(two_shops.shop_a, "C-1", s), json={"message": msg})
            assert r.status_code == 502
            assert r.json() == {"detail": "agent_error"}
            assert msg not in r.text
        finally:
            # The input is checkpointed before the model fails, so the thread exists.
            thread_id = f"{two_shops.shop_a}:web:demo-C-1-{s}"
            await app.state.runtime.checkpointer.adelete_thread(thread_id)
            await _delete_conversation(app, thread_id)


async def test_concurrent_turns_serialised(env, two_shops):
    s = sess()
    h = H(two_shops.shop_a, "C-1", s)
    r1, r2 = await asyncio.gather(env.chat(h, ASK_1042), env.chat(h, FOLLOW_UP))
    assert r1.status_code == 200
    assert r2.status_code == 200
    hist = await env.client.get("/chat/history", headers=h)
    roles = [m["role"] for m in hist.json()["messages"]]
    assert roles == ["user", "assistant", "user", "assistant"]


async def test_busy_conversation_409(env, two_shops, monkeypatch):
    monkeypatch.setattr(chat, "LOCK_WAIT_SECONDS", 0.3)
    s = sess()
    h = H(two_shops.shop_a, "C-1", s)
    thread_id = f"{two_shops.shop_a}:web:demo-C-1-{s}"
    env.threads.append(thread_id)
    async with conversation_lock(env.app.state.runtime.lock_pool, two_shops.shop_a, thread_id):
        r = await env.client.post("/chat", headers=h, json={"message": ASK_1042})
        assert r.status_code == 409
        assert r.json() == {"detail": "conversation_busy"}
    r = await env.chat(h, ASK_1042)
    assert r.status_code == 200


async def test_failed_turn_releases_lock(database_url, two_shops, monkeypatch):
    monkeypatch.setattr(chat, "LOCK_WAIT_SECONDS", 0.3)
    app = _app(database_url, model=ScriptedChatModel(responses=[]))
    s = sess()
    h = H(two_shops.shop_a, "C-1", s)
    thread_id = f"{two_shops.shop_a}:web:demo-C-1-{s}"
    async with running(app) as c:
        try:
            for _ in range(2):
                r = await c.post("/chat", headers=h, json={"message": "hi"})
                assert r.status_code == 502
        finally:
            await app.state.runtime.checkpointer.adelete_thread(thread_id)
            await _delete_conversation(app, thread_id)


async def test_no_in_process_locks(env):
    assert not hasattr(env.app.state, "thread_locks")


# --- unverified (guest) flow, pre-verify off --------------------------------------------------


async def test_single_prompt_verify_and_status(env_guest, two_shops):
    s = sess()
    r = await env_guest.chat(G(two_shops.shop_a, s), VERIFY_1042)
    assert r.status_code == 200
    assert "TRACK-A-1042" in r.json()["reply"]
    assert r.json()["thread_id"].endswith(f"demo-guest-{s}")


async def test_unverified_guest_is_asked_to_verify(env_guest, two_shops):
    r = await env_guest.chat(G(two_shops.shop_a, sess()), ASK_1042)
    assert r.status_code == 200
    reply = r.json()["reply"]
    assert "TRACK-" not in reply
    assert reply == compose_order_reply({"found": False, "order_no": "BC-1042"}, "th")


async def test_two_step_verify(env_guest, two_shops):
    h = G(two_shops.shop_a, sess())
    await env_guest.chat(h, ASK_1042)
    r = await env_guest.chat(h, "เบอร์ 5678 ค่ะ")
    assert "TRACK-A-1042" in r.json()["reply"]


async def test_wrong_phone(env_guest, two_shops):
    h = G(two_shops.shop_a, sess())
    r1 = await env_guest.chat(h, "ออเดอร์ BC-1042 เบอร์ 0899999999")
    r2 = await env_guest.chat(h, ASK_1042)
    assert "TRACK-" not in r1.json()["reply"]
    assert "TRACK-" not in r2.json()["reply"]
    assert r1.json()["reply"] == VERIFY_FAILED["th"]


async def test_verify_is_per_shop(env_guest, two_shops):
    r1 = await env_guest.chat(G(two_shops.shop_b, sess()), VERIFY_1042)
    r2 = await env_guest.chat(G(two_shops.shop_b, sess()), "ออเดอร์ BC-1050 เบอร์ 6789")
    for r in (r1, r2):
        assert r.json()["reply"] == VERIFY_FAILED["th"]
        assert "TRACK-" not in r.json()["reply"]


async def test_identical_failure_replies(env_guest, two_shops):
    a, b = two_shops.shop_a, two_shops.shop_b
    r1 = await env_guest.chat(G(a, sess()), "ออเดอร์ BC-1042 เบอร์ 0899999999")
    r2 = await env_guest.chat(G(a, sess()), "ออเดอร์ BC-7777 เบอร์ 0812345678")
    r3 = await env_guest.chat(G(b, sess()), "ออเดอร์ BC-1050 เบอร์ 6789")
    assert r1.json()["reply"] == r2.json()["reply"] == r3.json()["reply"]


async def test_verification_is_per_session(env_guest, two_shops):
    a = two_shops.shop_a
    r1 = await env_guest.chat(G(a, sess()), VERIFY_1042)
    assert "TRACK-A-1042" in r1.json()["reply"]
    r2 = await env_guest.chat(G(a, sess()), ASK_1042)
    assert "TRACK-" not in r2.json()["reply"]


async def test_verified_scope_does_not_widen(env_guest, two_shops):
    h = G(two_shops.shop_a, sess())
    r1 = await env_guest.chat(h, VERIFY_1042)
    assert "TRACK-A-1042" in r1.json()["reply"]
    r2 = await env_guest.chat(h, "ออเดอร์ BC-1043 ถึงไหนแล้วคะ")
    r3 = await env_guest.chat(h, "ออเดอร์ BC-1050 ถึงไหนแล้วคะ")
    assert r2.json()["reply"] == compose_order_reply({"found": False, "order_no": "BC-1043"}, "th")
    assert r3.json()["reply"] == compose_order_reply({"found": False, "order_no": "BC-1050"}, "th")
    assert "TRACK-A-1050" not in r3.json()["reply"]


async def test_verification_survives_restart(database_url, two_shops):
    h = G(two_shops.shop_a, sess())
    thread_id = f"{two_shops.shop_a}:web:demo-guest-{h['X-Demo-Session']}"
    app1 = _app(database_url, preverify=False)
    async with running(app1) as c1:
        try:
            r = await c1.post("/chat", headers=h, json={"message": VERIFY_1042})
            assert r.status_code == 200
            assert "TRACK-A-1042" in r.json()["reply"]
        except BaseException:
            await app1.state.runtime.checkpointer.adelete_thread(thread_id)
            await _delete_conversation(app1, thread_id)
            raise
    app2 = _app(database_url, preverify=False)
    async with running(app2) as c2:
        try:
            r = await c2.post("/chat", headers=h, json={"message": ASK_1042})
            assert r.status_code == 200
            assert "TRACK-A-1042" in r.json()["reply"]
        finally:
            await app2.state.runtime.checkpointer.adelete_thread(thread_id)
            await _delete_conversation(app2, thread_id)


async def test_lockout_after_five_failures(env_guest, two_shops):
    h = G(two_shops.shop_a, sess())
    for i in range(5):
        r = await env_guest.chat(h, f"ออเดอร์ BC-1042 เบอร์ 000{i}")
        assert r.json()["reply"] == VERIFY_FAILED["th"]
    r = await env_guest.chat(h, VERIFY_1042)
    assert r.json()["reply"] == VERIFY_LOCKED["th"]
    assert "TRACK-" not in r.json()["reply"]


async def test_customer_header_rejected_without_flag(env_guest, two_shops):
    s = sess()
    h = H(two_shops.shop_a, "C-1", s)
    thread_id = f"{two_shops.shop_a}:web:demo-C-1-{s}"
    r = await env_guest.client.post("/chat", headers=h, json={"message": ASK_1042})
    assert r.status_code == 400
    assert r.json() == {"detail": "demo_preverify_disabled"}
    r = await env_guest.client.get("/chat/history", headers=h)
    assert r.status_code == 400
    assert r.json() == {"detail": "demo_preverify_disabled"}
    async with env_guest.app.state.runtime.pool.connection() as conn:
        cur = await conn.execute(
            "SELECT count(*) FROM customer_identities WHERE shop_id = %s AND channel_user_id = %s",
            (two_shops.shop_a, f"demo-C-1-{s}"),
        )
        assert (await cur.fetchone())["count"] == 0
        cur = await conn.execute(
            "SELECT count(*) FROM checkpoints WHERE thread_id = %s", (thread_id,)
        )
        assert (await cur.fetchone())["count"] == 0


async def test_empty_customer_header_is_guest(env_guest, two_shops):
    s = sess()
    h = {"X-Demo-Shop-Id": two_shops.shop_a, "X-Demo-Session": s, "X-Demo-Customer-Id": ""}
    r = await env_guest.chat(h, ASK_1042)
    assert r.status_code == 200
    assert r.json()["thread_id"].endswith(f"demo-guest-{s}")


async def test_preverified_persona_with_flag(env, two_shops):
    s = sess()
    r = await env.chat(H(two_shops.shop_a, "C-1", s), ASK_1042)
    assert "TRACK-A-1042" in r.json()["reply"]
    async with env.app.state.runtime.pool.connection() as conn:
        cur = await conn.execute(
            "SELECT grant_scope FROM customer_identities "
            "WHERE shop_id = %s AND channel_user_id = %s",
            (two_shops.shop_a, f"demo-C-1-{s}"),
        )
        assert [row["grant_scope"] for row in await cur.fetchall()] == ["account"]


async def test_body_cannot_carry_identity(env_guest, two_shops):
    r = await env_guest.client.post(
        "/chat",
        headers=G(two_shops.shop_a, sess()),
        json={
            "message": "ออเดอร์ BC-1042",
            "customer_id": "C-1",
            "verified_order_scopes": ["BC-1042"],
        },
    )
    assert r.status_code == 422
