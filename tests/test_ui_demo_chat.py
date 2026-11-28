import sys
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

# First render loads pandas for the demo-data table; ~3.7 s cold on Windows, over the 3 s default.
APP_TIMEOUT = 15

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
if str(UI_DIR) not in sys.path:
    sys.path.insert(0, str(UI_DIR))

import api_client

PAGE = str(UI_DIR / "demo_chat.py")
HISTORY = [
    {"role": "user", "text": "สวัสดี"},
    {"role": "assistant", "text": "สวัสดีค่ะ"},
]
HEALTH = {"status": "ok", "model": "fake:rules", "demo_mode": True, "demo_preverify": False}
HEALTH_PREVERIFY = {**HEALTH, "demo_preverify": True}
EXAMPLE_PROMPT = "ออเดอร์ BC-1042 เบอร์ 0812345678"


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr(api_client, "fetch_history", lambda base_url, identity, **kw: HISTORY)
    monkeypatch.setattr(api_client, "fetch_health", lambda base_url, **kw: HEALTH)
    return monkeypatch


def _customer_boxes(at):
    return [sb for sb in at.sidebar.selectbox if sb.label == "Customer"]


def test_default_page_has_no_customer_selector(patched):
    at = AppTest.from_file(PAGE, default_timeout=APP_TIMEOUT).run()

    assert not at.exception
    assert len(at.chat_message) == 2
    assert len(at.sidebar.selectbox) == 1
    assert _customer_boxes(at) == []
    assert len(at.sidebar.warning) == 0
    assert any(EXAMPLE_PROMPT in i.value for i in at.sidebar.info)


def test_preverify_page_has_customer_selector(patched):
    patched.setattr(api_client, "fetch_health", lambda base_url, **kw: HEALTH_PREVERIFY)
    at = AppTest.from_file(PAGE, default_timeout=APP_TIMEOUT).run()

    assert not at.exception
    assert len(_customer_boxes(at)) == 1
    assert len(at.sidebar.selectbox) == 2
    assert len(at.sidebar.warning) == 1


def test_page_shows_errors_when_api_unreachable(patched):
    def unreachable(*args, **kwargs):
        raise api_client.ChatApiError(None, "cannot reach API")

    patched.setattr(api_client, "fetch_history", unreachable)
    patched.setattr(api_client, "fetch_health", unreachable)

    at = AppTest.from_file(PAGE, default_timeout=APP_TIMEOUT).run()

    assert not at.exception
    assert len(at.error) >= 1
    assert _customer_boxes(at) == []


def _send(patched, health):
    calls = []

    def recorder(base_url, identity, message, **kwargs):
        calls.append((identity, message))
        return {"reply": "ตอบแล้วค่ะ", "thread_id": "t", "turn_id": "u"}

    patched.setattr(api_client, "send_message", recorder)
    patched.setattr(api_client, "fetch_health", lambda base_url, **kw: health)
    at = AppTest.from_file(PAGE, default_timeout=APP_TIMEOUT).run()
    at.chat_input[0].set_value("ออเดอร์ BC-1042").run()
    return at, calls


def test_sending_message_as_guest_has_no_customer(patched):
    at, calls = _send(patched, HEALTH)

    assert len(calls) == 1
    identity, message = calls[0]
    assert message == "ออเดอร์ BC-1042"
    assert identity.shop_id == "baan-bai-cha"
    assert identity.customer_id is None
    assert not at.exception


def test_sending_message_with_persona_calls_api_with_identity(patched):
    at, calls = _send(patched, HEALTH_PREVERIFY)

    assert len(calls) == 1
    identity, message = calls[0]
    assert message == "ออเดอร์ BC-1042"
    assert identity.shop_id == "baan-bai-cha"
    assert identity.customer_id == "C-0001"
    assert not at.exception


@pytest.mark.parametrize(
    ("status", "detail", "expected"),
    [
        (
            400,
            "demo_preverify_disabled",
            (
                "Pre-verified personas are disabled on this API. "
                "Set SUPPORTKIT_DEMO_PREVERIFY=true or use the verification flow."
            ),
        ),
        (409, "conversation_busy", "This conversation is busy. Try again in a moment."),
    ],
)
def test_send_errors_are_mapped(patched, status, detail, expected):
    def failing(base_url, identity, message, **kwargs):
        raise api_client.ChatApiError(status, detail)

    patched.setattr(api_client, "send_message", failing)
    at = AppTest.from_file(PAGE, default_timeout=APP_TIMEOUT).run()
    at.chat_input[0].set_value("hi").run()

    assert not at.exception
    assert [e.value for e in at.error] == [expected]
