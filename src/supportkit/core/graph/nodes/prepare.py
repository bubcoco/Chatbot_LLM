"""prepare: reset per-turn fields and re-derive identity from the database."""

from collections.abc import Awaitable, Callable, Sequence
from uuid import uuid4

from langchain_core.messages import HumanMessage
from langgraph.runtime import Runtime
from langgraph.types import Overwrite

from supportkit.core.graph.state import SupportContext, SupportState
from supportkit.core.tenancy.context import ChannelUser
from supportkit.core.tenancy.repositories import VerifiedIdentity
from supportkit.core.text import detect_language

IdentityLoader = Callable[[ChannelUser, Sequence[str]], Awaitable[VerifiedIdentity]]


def make_prepare_node(
    load_identity: IdentityLoader | None,
) -> Callable[[SupportState, Runtime[SupportContext]], Awaitable[dict]]:
    async def prepare(state: SupportState, runtime: Runtime[SupportContext]) -> dict:
        last_human = next(
            (m for m in reversed(state["messages"]) if isinstance(m, HumanMessage)), None
        )
        text = last_human.text if last_human is not None else ""
        # A message with no letters (a bare phone number or order digits) carries no language:
        # keep the previous turn's language instead of flipping to "en".
        has_letters = any("฀" <= ch <= "๿" or (ch.isascii() and ch.isalpha()) for ch in text)
        language = detect_language(text) if has_letters else (state.get("language") or "th")
        # No loader means no identity, never "trust the state". Database errors are not caught:
        # a failed revalidation fails the turn and never falls back to the stored values.
        if load_identity is None:
            identity = VerifiedIdentity(None, ())
        else:
            identity = await load_identity(
                runtime.context.user, state.get("verified_order_scopes") or []
            )
        return {
            "turn_id": uuid4().hex,
            "language": language,
            "verified_customer_id": identity.customer_id,
            "verified_order_scopes": Overwrite(list(identity.order_scopes)),
            "tool_rounds": 0,
            "tool_failures": 0,
            "guard_attempts": 0,
            "guard_violations": [],
            "escalation_reasons": [],
            "draft_reply": None,
            "staff_decision": None,
            "final_reply": None,
            "usage": [],
        }

    return prepare
