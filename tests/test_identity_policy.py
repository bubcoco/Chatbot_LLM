"""Spec 07: identity policy, settings, system prompt and tool schema (no database)."""

import json

import pytest
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import ValidationError

from supportkit.api.app import create_app
from supportkit.core.graph.prompts import build_system_prompt
from supportkit.core.graph.state import SupportContext
from supportkit.core.tools.identity import IdentityPolicy, build_identity_tools
from supportkit.settings import Settings

CTX = SupportContext("t-policy", "web", "u-abcdef12", "2026-11-15T12:00:00+07:00")


def test_policy_defaults():
    p = IdentityPolicy()
    assert (p.grant, p.phone_match, p.max_failed_per_hour) == ("order", "last4", 5)


def test_policy_account_full_ok():
    IdentityPolicy("account", "full")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"grant": "account", "phone_match": "last4"},
        {"grant": "all"},
        {"phone_match": "any"},
        {"max_failed_per_hour": 0},
        {"max_failed_per_hour": 101},
        {"max_failed_per_hour": True},
    ],
)
def test_policy_rejects(kwargs):
    with pytest.raises(ValueError):
        IdentityPolicy(**kwargs)


def test_settings_env(monkeypatch):
    monkeypatch.setenv("SUPPORTKIT_IDENTITY_GRANT", "account")
    monkeypatch.setenv("SUPPORTKIT_IDENTITY_PHONE_MATCH", "full")
    monkeypatch.setenv("SUPPORTKIT_IDENTITY_MAX_FAILED_PER_HOUR", "7")
    s = Settings(_env_file=None)
    assert s.supportkit_identity_grant == "account"
    assert s.supportkit_identity_phone_match == "full"
    assert s.supportkit_identity_max_failed_per_hour == 7


def test_settings_invalid_grant(monkeypatch):
    monkeypatch.setenv("SUPPORTKIT_IDENTITY_GRANT", "admin")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_create_app_rejects_account_with_last4(monkeypatch):
    monkeypatch.delenv("SUPPORTKIT_IDENTITY_PHONE_MATCH", raising=False)
    with pytest.raises(ValueError, match="full phone match"):
        create_app(Settings(_env_file=None, supportkit_identity_grant="account"))


def test_prompt_defaults():
    p = build_system_prompt(CTX)
    assert "Orders verified in this conversation: none" in p
    assert "Account verified: no" in p
    for placeholder in ("{now}", "{verified_orders}", "{account_verified}"):
        assert placeholder not in p


def test_prompt_with_scopes():
    p = build_system_prompt(CTX, verified_orders=["BC-1042", "BC-1071"], account_verified=True)
    assert "BC-1042, BC-1071" in p
    assert "Account verified: yes" in p
    assert CTX.shop_id not in p
    assert CTX.channel_user_id not in p


def test_tool_schema_exposes_only_order_and_phone():
    tool = build_identity_tools(None, IdentityPolicy())[0]  # type: ignore[arg-type]
    assert list(tool.args) == ["order_no", "phone"]
    text = json.dumps(convert_to_openai_tool(tool))
    for banned in ("shop_id", "customer_id", "runtime", "channel_user_id"):
        assert banned not in text
