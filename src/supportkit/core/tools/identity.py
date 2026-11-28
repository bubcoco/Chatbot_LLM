"""verify_identity: order number + phone -> a verified order scope for this conversation.

Tenant and channel identity come from runtime.context only, never from tool arguments.
Every failure path returns the same constant payload; nothing here logs or echoes the order
number, the phone, or any customer identifier.
"""

import hmac
import json
import logging
from dataclasses import dataclass
from typing import Literal

import psycopg
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, tool
from langgraph.prebuilt import ToolRuntime
from langgraph.types import Command
from psycopg_pool import AsyncConnectionPool

from supportkit.core.graph.state import SupportContext
from supportkit.core.tenancy import repositories
from supportkit.core.thai_text import normalize_order_no, normalize_phone, phone_last4

logger = logging.getLogger(__name__)

VERIFIED_FALSE = json.dumps({"verified": False})
TOO_MANY_ATTEMPTS = json.dumps({"verified": False, "reason": "too_many_attempts"})
UNAVAILABLE = json.dumps({"error": "temporarily_unavailable"})


@dataclass(frozen=True, slots=True)
class IdentityPolicy:
    grant: Literal["order", "account"] = "order"
    phone_match: Literal["last4", "full"] = "last4"
    max_failed_per_hour: int = 5

    def __post_init__(self) -> None:
        if self.grant not in ("order", "account"):
            raise ValueError(f"invalid identity grant: {self.grant!r}")
        if self.phone_match not in ("last4", "full"):
            raise ValueError(f"invalid identity phone_match: {self.phone_match!r}")
        n = self.max_failed_per_hour
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= 100:
            raise ValueError("max_failed_per_hour must be an int in 1..100")
        if self.grant == "account" and self.phone_match == "last4":
            raise ValueError("account grant requires full phone match")


def build_identity_tools(pool: AsyncConnectionPool, policy: IdentityPolicy) -> list[BaseTool]:
    """Returns [verify_identity]. The tool closes over `pool` and `policy`."""

    def reply(runtime: ToolRuntime, payload: str, **state: object) -> Command:
        message = ToolMessage(payload, tool_call_id=runtime.tool_call_id, name="verify_identity")
        return Command(update={**state, "messages": [message]})

    @tool
    async def verify_identity(order_no: str, phone: str, runtime: ToolRuntime[SupportContext]) -> Command:
        """Verify that the customer you are talking to owns ONE order, using the order number and the
        phone number that was used for that order (the full number or its last 4 digits). Call it when
        the customer has given both. Returns JSON.
        {"verified": true}: the order is now available; call get_order_status for it in your NEXT step,
        never in the same step. {"verified": false}: the details did not match; do not say which part
        was wrong, ask the customer to check both. "reason": "too_many_attempts": verification is
        temporarily locked; ask the customer to try again later.

        Args:
            order_no: The order number exactly as the customer wrote it, e.g. "BC-1042".
            phone: The phone number or last 4 digits exactly as the customer wrote them.
        """
        user = runtime.context.user
        norm = normalize_order_no(order_no)
        full = policy.phone_match == "full"
        supplied = normalize_phone(phone) if full else phone_last4(phone)
        outcome = "error"
        try:
            # The failure insert happens inside this transaction, which commits normally because
            # a failed verification returns instead of raising.
            async with pool.connection() as conn, conn.transaction():
                by_user, by_order = await repositories.count_recent_failures(conn, user, norm)
                if (
                    by_user >= policy.max_failed_per_hour
                    or by_order >= policy.max_failed_per_hour
                ):
                    outcome = "locked"
                    return reply(runtime, TOO_MANY_ATTEMPTS)
                owner = None
                if norm is not None and supplied is not None:
                    owner = await repositories.find_order_owner(conn, user.shop_id, norm)
                stored = None
                if owner is not None and owner.phone:
                    stored = normalize_phone(owner.phone) if full else phone_last4(owner.phone)
                matched = (
                    owner is not None
                    and stored is not None
                    and supplied is not None
                    and hmac.compare_digest(stored, supplied)
                )
                if not matched or owner is None:
                    await repositories.record_failure(conn, user, norm)
                    outcome = "failed"
                    return reply(runtime, VERIFIED_FALSE)
                await repositories.link_identity(conn, user, owner.customer_id, policy.grant)
                state: dict[str, object] = {"verified_order_scopes": [owner.order_no]}
                if policy.grant == "account":
                    identity = await repositories.load_verified_identity(conn, user, [])
                    state["verified_customer_id"] = identity.customer_id
                outcome = "ok"
                payload = json.dumps({"verified": True, "order_no": owner.order_no})
                return reply(runtime, payload, **state)
        except psycopg.Error as exc:
            outcome = "error"
            # Type only: Postgres error text/DETAIL can carry key values (customer ids, order numbers).
            logger.error("verify_identity failed: %s", type(exc).__name__)
            return reply(runtime, UNAVAILABLE)
        finally:
            logger.info("identity_verify shop_id=%s outcome=%s", user.shop_id, outcome)

    return [verify_identity]
