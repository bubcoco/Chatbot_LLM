"""Tenant-scoped SQL. Every function filters on shop_id taken from the TenantContext/argument."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

import psycopg
from psycopg.rows import dict_row

from supportkit.core.tenancy.context import ChannelUser, TenantContext


@dataclass(frozen=True, slots=True)
class ShipmentSummary:
    carrier: str
    tracking_no: str
    status: str
    shipped_at: datetime | None
    estimated_delivery_date: date | None
    delivered_at: datetime | None


@dataclass(frozen=True, slots=True)
class OrderStatusRecord:
    order_no: str
    status: str
    payment_status: str
    ordered_at: datetime
    total_thb: Decimal
    item_count: int
    synced_at: datetime
    shipment: ShipmentSummary | None


_ORDER_STATUS_SQL = """
SELECT o.order_no, o.status, o.payment_status, o.ordered_at, o.total_thb, o.synced_at,
       (SELECT COALESCE(SUM(i.qty), 0) FROM order_items i
         WHERE i.shop_id = o.shop_id AND i.order_id = o.order_id) AS item_count,
       s.carrier, s.tracking_no, s.status AS shipment_status,
       s.shipped_at, s.estimated_delivery_date, s.delivered_at
FROM orders o
LEFT JOIN LATERAL (
    SELECT sh.carrier, sh.tracking_no, sh.status, sh.shipped_at,
           sh.estimated_delivery_date, sh.delivered_at
    FROM shipments sh
    WHERE sh.shop_id = o.shop_id AND sh.order_id = o.order_id
    ORDER BY sh.shipped_at DESC NULLS LAST, sh.shipment_id DESC
    LIMIT 1
) s ON TRUE
WHERE o.shop_id = %(shop_id)s AND o.order_no = %(order_no)s
  AND EXISTS (
      SELECT 1 FROM customer_identities ci
      WHERE ci.shop_id = o.shop_id AND ci.customer_id = o.customer_id
        AND ci.channel = %(channel)s AND ci.channel_user_id = %(uid)s
        AND (ci.grant_scope = 'account' OR o.order_no = ANY(%(scopes)s::text[]))
  )
"""

_ACCOUNT_CUSTOMER_SQL = """
SELECT customer_id FROM customer_identities
WHERE shop_id = %(shop_id)s AND channel = %(channel)s AND channel_user_id = %(uid)s
  AND grant_scope = 'account'
ORDER BY is_primary DESC, verified_at, customer_id
LIMIT 1
"""

_VALID_SCOPES_SQL = """
SELECT o.order_no FROM orders o
JOIN customer_identities ci
  ON ci.shop_id = o.shop_id AND ci.customer_id = o.customer_id
WHERE o.shop_id = %(shop_id)s AND ci.channel = %(channel)s AND ci.channel_user_id = %(uid)s
  AND o.order_no = ANY(%(scopes)s::text[])
"""

_LINK_SQL = """
INSERT INTO customer_identities (shop_id, channel, channel_user_id, customer_id, is_primary, grant_scope)
VALUES (%(shop_id)s, %(channel)s, %(uid)s, %(customer_id)s,
        (%(allow_primary)s AND NOT EXISTS (SELECT 1 FROM customer_identities
                    WHERE shop_id = %(shop_id)s AND channel = %(channel)s
                      AND channel_user_id = %(uid)s AND is_primary)),
        %(grant_scope)s)
ON CONFLICT (shop_id, channel, channel_user_id, customer_id) DO UPDATE
SET verified_at = now(),
    grant_scope = CASE WHEN customer_identities.grant_scope = 'account'
                         OR EXCLUDED.grant_scope = 'account' THEN 'account' ELSE 'order' END
"""


_ORDER_OWNER_SQL = """
SELECT o.order_no, o.customer_id, c.phone
FROM orders o JOIN customers c ON c.shop_id = o.shop_id AND c.customer_id = o.customer_id
WHERE o.shop_id = %s AND o.order_no = %s
"""

_COUNT_FAILURES_SQL = """
SELECT count(*) FILTER (WHERE channel = %(channel)s AND channel_user_id = %(uid)s) AS by_user,
       count(*) FILTER (WHERE order_no = %(order_no)s) AS by_order
FROM verification_failures
WHERE shop_id = %(shop_id)s AND created_at > now() - interval '1 hour'
"""

_RECORD_FAILURE_SQL = """
INSERT INTO verification_failures (shop_id, channel, channel_user_id, order_no) VALUES (%s, %s, %s, %s)
"""

_ONE_PRIMARY_INDEX = "customer_identities_one_primary_idx"


@dataclass(frozen=True, slots=True)
class OrderOwner:
    order_no: str
    customer_id: str
    phone: str | None


@dataclass(frozen=True, slots=True)
class VerifiedIdentity:
    customer_id: str | None  # the channel user's account-level customer, else None
    order_scopes: tuple[str, ...]  # the requested scopes that are still valid, in input order


def _user_params(user: ChannelUser) -> dict[str, str]:
    return {"shop_id": user.shop_id, "channel": user.channel, "uid": user.channel_user_id}


async def load_verified_identity(
    conn: psycopg.AsyncConnection, user: ChannelUser, scopes: Sequence[str]
) -> VerifiedIdentity:
    """Re-derive identity from customer_identities. Never trusts the caller's scopes."""
    params = _user_params(user)
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_ACCOUNT_CUSTOMER_SQL, params)
        row = await cur.fetchone()
        customer_id = row["customer_id"] if row is not None else None
        requested = list(dict.fromkeys(scopes))
        valid: set[str] = set()
        if requested:
            await cur.execute(_VALID_SCOPES_SQL, {**params, "scopes": requested})
            valid = {r["order_no"] for r in await cur.fetchall()}
    return VerifiedIdentity(customer_id, tuple(o for o in requested if o in valid))


async def link_identity(
    conn: psycopg.AsyncConnection,
    user: ChannelUser,
    customer_id: str,
    grant_scope: Literal["order", "account"],
) -> None:
    """Server-side only. A grant is never downgraded; is_primary of an existing row never changes."""
    params = {**_user_params(user), "customer_id": customer_id, "grant_scope": grant_scope}
    try:
        # Savepoint: a unique violation must not poison a caller's open transaction.
        async with conn.transaction():
            await conn.execute(_LINK_SQL, {**params, "allow_primary": True})
    except psycopg.errors.UniqueViolation as exc:
        # Two concurrent first links for one channel user both tried is_primary; the loser retries
        # as a non-primary link. Any other unique violation is a real error.
        if exc.diag.constraint_name != _ONE_PRIMARY_INDEX:
            raise
        async with conn.transaction():
            await conn.execute(_LINK_SQL, {**params, "allow_primary": False})


async def get_order_status(
    conn: psycopg.AsyncConnection, user: ChannelUser, order_no: str, scopes: Sequence[str]
) -> OrderStatusRecord | None:
    params = {**_user_params(user), "order_no": order_no, "scopes": list(scopes)}
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_ORDER_STATUS_SQL, params)
        row = await cur.fetchone()
    if row is None:
        return None
    shipment = None
    if row["tracking_no"] is not None:
        shipment = ShipmentSummary(
            carrier=row["carrier"],
            tracking_no=row["tracking_no"],
            status=row["shipment_status"],
            shipped_at=row["shipped_at"],
            estimated_delivery_date=row["estimated_delivery_date"],
            delivered_at=row["delivered_at"],
        )
    return OrderStatusRecord(
        order_no=row["order_no"],
        status=row["status"],
        payment_status=row["payment_status"],
        ordered_at=row["ordered_at"],
        total_thb=row["total_thb"],
        item_count=int(row["item_count"]),
        synced_at=row["synced_at"],
        shipment=shipment,
    )


async def customer_exists(conn: psycopg.AsyncConnection, tenant: TenantContext) -> bool:
    """True iff tenant.customer_id is not None and that customer row exists in tenant.shop_id."""
    if tenant.customer_id is None:
        return False
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT 1 FROM customers WHERE shop_id = %s AND customer_id = %s",
            (tenant.shop_id, tenant.customer_id),
        )
        return await cur.fetchone() is not None


async def shop_has_customers(conn: psycopg.AsyncConnection, shop_id: str) -> bool:
    """True iff at least one customers row has this shop_id (Phase 1 stand-in for 'shop exists')."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT 1 FROM customers WHERE shop_id = %s LIMIT 1", (shop_id,))
        return await cur.fetchone() is not None


async def find_order_owner(
    conn: psycopg.AsyncConnection, shop_id: str, order_no: str
) -> OrderOwner | None:
    """PRE-AUTHORIZATION read. Only core/tools/identity.py may call this; its result never leaves that module."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_ORDER_OWNER_SQL, (shop_id, order_no))
        row = await cur.fetchone()
    if row is None:
        return None
    return OrderOwner(row["order_no"], row["customer_id"], row["phone"])


async def count_recent_failures(
    conn: psycopg.AsyncConnection, user: ChannelUser, order_no: str | None
) -> tuple[int, int]:
    """(failures by this channel user, failures against this order_no) in the last hour, database clock."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_COUNT_FAILURES_SQL, {**_user_params(user), "order_no": order_no})
        row = await cur.fetchone()
    return (int(row["by_user"]), int(row["by_order"])) if row is not None else (0, 0)


async def record_failure(
    conn: psycopg.AsyncConnection, user: ChannelUser, order_no: str | None
) -> None:
    await conn.execute(
        _RECORD_FAILURE_SQL, (user.shop_id, user.channel, user.channel_user_id, order_no)
    )
