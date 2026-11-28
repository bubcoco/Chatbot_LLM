"""Graph context and state (PLAN.md 2.7)."""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal, TypedDict
from zoneinfo import ZoneInfo

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages

from supportkit.core.tenancy.context import CHANNEL_USER_ID_RE, ChannelUser

__all__ = [
    "CHANNEL_USER_ID_RE",
    "SupportContext",
    "SupportState",
    "add_order_scopes",
    "bangkok_now",
    "replace_value",
    "thread_id_for",
]


@dataclass(frozen=True)
class SupportContext:
    """Server-supplied only, never checkpointed. Carries no customer identity."""

    shop_id: str
    channel: Literal["line", "web"]
    channel_user_id: str
    now: str  # ISO datetime, Asia/Bangkok

    def __post_init__(self) -> None:
        ChannelUser(self.shop_id, self.channel, self.channel_user_id)  # validates all three

    @property
    def user(self) -> ChannelUser:
        return ChannelUser(self.shop_id, self.channel, self.channel_user_id)


def thread_id_for(ctx: SupportContext) -> str:
    return f"{ctx.shop_id}:{ctx.channel}:{ctx.channel_user_id}"


def bangkok_now() -> str:
    return datetime.now(ZoneInfo("Asia/Bangkok")).isoformat(timespec="seconds")


def replace_value(current: str | None, update: str | None) -> str | None:
    """Reducer: last write wins (lets parallel tool calls write the key in one step)."""
    return update


def add_order_scopes(current: list[str] | None, update: list[str]) -> list[str]:
    """Reducer: append the order numbers not already present, keeping order. Never removes."""
    merged = list(current or [])
    for order_no in update:
        if order_no not in merged:
            merged.append(order_no)
    return merged


class SupportState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    summary: str  # summary of older, removed messages
    # --- identity cache: written only by prepare and verify_identity ---
    verified_customer_id: Annotated[str | None, replace_value]
    verified_order_scopes: Annotated[list[str], add_order_scopes]
    # --- per-turn fields (reset in prepare) ---
    turn_id: str
    language: Literal["th", "en"]
    triage: dict | None  # intent, in_scope, injection_risk, sentiment, wants_human
    memory_context: str  # memory formatted for the prompt
    in_business_hours: bool
    tool_rounds: int
    tool_failures: int
    guard_attempts: int
    guard_violations: list[str]
    escalation_reasons: list[str]
    draft_reply: str | None
    staff_decision: dict | None  # {action, text, staff_id}
    handoff_mode: Literal["none", "human"]
    final_reply: str | None
    usage: list[dict]  # {node, model, input_tokens, output_tokens}
