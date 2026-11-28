# supportkit

Config-driven AI customer support agent for Thai online shops, built with LangGraph.

> Work in progress. Currently at **Phase 1b** (order-status tool, Postgres-checkpointed graph, demo chat, order-number + phone identity verification).

## Quick start (dev)

Requires Docker (on Windows: WSL2 with "Virtual Machine Platform" enabled).

```bash
cp .env.example .env
docker compose up -d db
uv sync
uv run supportkit migrate
uv run supportkit seed
uv run pytest
uv run pytest -q tests/test_thai_text.py --cov=supportkit.core.thai_text --cov-branch --cov-fail-under=100
uv run supportkit eval --require-all            # 24 cases, built-in fake model, no API key

# demo (two terminals)
SUPPORTKIT_DEMO_MODE=true uv run supportkit serve
uv run streamlit run ui/demo_chat.py
```

On PowerShell, set the demo flag inline: `$env:SUPPORTKIT_DEMO_MODE='true'; uv run supportkit serve`

Open the page and type `ออเดอร์ BC-1042 เบอร์ 0812345678`. The assistant verifies the order against the phone number and answers with the shipment status in the same reply. The sidebar lists more demo orders and phone endings (all data is fake).

To run migrations inside the container instead of on the host: `docker compose run --rm migrate`.

Integration tests in `tests/integration/` need Postgres plus `supportkit migrate` and `supportkit seed`, and are skipped when Postgres is unreachable (CI fails on any skip).

## Models

The default `SUPPORTKIT_MODEL=fake:rules` is a deterministic rule-based stand-in, not an LLM. To use a real model, set `SUPPORTKIT_MODEL=anthropic:<model-id>` and `ANTHROPIC_API_KEY`.

## Demo mode

`/chat` exists only with `SUPPORTKIT_DEMO_MODE=true`. The `X-Demo-Shop-Id` and `X-Demo-Session` headers choose the shop and the conversation; they do not say who the customer is. A conversation starts unverified, and the only way to see an order is to verify it with its order number and phone number. With `SUPPORTKIT_DEMO_PREVERIFY=true` the optional `X-Demo-Customer-Id` header starts a conversation already verified as that customer; this is a shortcut for demos and tests and must never be enabled on an exposed server. Real channels (LINE) arrive in Phase 3.

## Identity verification

- A customer proves an order with the order number plus the phone number used for it. By default the last 4 digits are compared, and a successful check unlocks that one order for the conversation.
- Order numbers are accepted as `BC-1042`, `bc1042`, `BC 1042`, `#BC-1042` or with Thai digits; phone numbers with or without the leading 0, with `+66`, with spaces, hyphens or Thai digits.
- Wrong phone, unknown order and an order from another shop all get the same answer.
- After 5 failed attempts in an hour (per chat user, and per order number) verification is locked for that hour. `supportkit seed` clears the lock for the demo shops.
- Settings: `SUPPORTKIT_IDENTITY_GRANT`, `SUPPORTKIT_IDENTITY_PHONE_MATCH`, `SUPPORTKIT_IDENTITY_MAX_FAILED_PER_HOUR` (see `.env.example`).
