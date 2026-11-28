"""Runtime wiring: pool -> checkpointer -> tools -> model -> graph."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass

from langchain_core.language_models.chat_models import BaseChatModel
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph.state import CompiledStateGraph
from psycopg_pool import AsyncConnectionPool

from supportkit.core.graph.builder import build_support_graph
from supportkit.core.llm.factory import get_chat_model
from supportkit.core.tenancy import repositories
from supportkit.core.tenancy.context import ChannelUser
from supportkit.core.tools.identity import IdentityPolicy, build_identity_tools
from supportkit.core.tools.orders import build_order_tools
from supportkit.db import create_lock_pool, create_pool


@dataclass(frozen=True)
class SupportRuntime:
    pool: AsyncConnectionPool
    checkpointer: AsyncPostgresSaver
    graph: CompiledStateGraph
    model_spec: str
    lock_pool: AsyncConnectionPool


@asynccontextmanager
async def open_runtime(
    database_url: str,
    model_spec: str,
    *,
    model: BaseChatModel | None = None,
    identity_policy: IdentityPolicy | None = None,
) -> AsyncIterator[SupportRuntime]:
    async with create_pool(database_url) as pool, create_lock_pool(database_url) as lock_pool:
        # No setup(): `supportkit migrate` owns the checkpointer tables.
        checkpointer = AsyncPostgresSaver(pool)
        tools = [*build_order_tools(pool), *build_identity_tools(pool, identity_policy or IdentityPolicy())]
        chat_model = model or get_chat_model(model_spec)

        async def load_identity(
            user: ChannelUser, scopes: Sequence[str]
        ) -> repositories.VerifiedIdentity:
            async with pool.connection() as conn:
                return await repositories.load_verified_identity(conn, user, scopes)

        graph = build_support_graph(
            chat_model, tools, checkpointer, model_name=model_spec, load_identity=load_identity
        )
        yield SupportRuntime(pool, checkpointer, graph, model_spec, lock_pool)
