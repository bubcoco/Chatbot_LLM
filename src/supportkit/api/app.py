"""FastAPI app factory."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from langchain_core.language_models.chat_models import BaseChatModel

from supportkit.api import chat
from supportkit.bootstrap import open_runtime
from supportkit.core.tools.identity import IdentityPolicy
from supportkit.settings import Settings, get_settings

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, *, model: BaseChatModel | None = None) -> FastAPI:
    settings = settings or get_settings()
    # Built here, not in the lifespan: an invalid combination fails before the server starts.
    identity_policy = IdentityPolicy(
        settings.supportkit_identity_grant,
        settings.supportkit_identity_phone_match,
        settings.supportkit_identity_max_failed_per_hour,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with open_runtime(
            settings.database_url,
            settings.supportkit_model,
            model=model,
            identity_policy=identity_policy,
        ) as rt:
            app.state.runtime = rt
            yield

    demo = settings.supportkit_demo_mode
    if demo:
        app = FastAPI(title="supportkit", lifespan=lifespan)
    else:
        app = FastAPI(
            title="supportkit",
            lifespan=lifespan,
            docs_url=None,
            redoc_url=None,
            openapi_url=None,
        )
    app.state.settings = settings

    @app.get("/health")
    async def health() -> dict:
        return {
            "status": "ok",
            "model": settings.supportkit_model,
            "demo_mode": settings.supportkit_demo_mode,
            "demo_preverify": settings.supportkit_demo_mode and settings.supportkit_demo_preverify,
        }

    if demo:
        app.include_router(chat.router)
        logger.warning(
            "DEMO MODE: /chat trusts X-Demo-* identity headers. Do not expose this server."
        )
        if settings.supportkit_demo_preverify:
            logger.warning(
                "DEMO PREVERIFY: X-Demo-Customer-Id grants account-level access without "
                "verification. Never enable outside a local demo."
            )
    return app
