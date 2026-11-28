"""Process-level settings (env vars). Per-shop settings live in clients/<shop>/config.yaml."""

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql://supportkit:supportkit-dev@localhost:5432/supportkit"
    supportkit_model: str = "fake:rules"  # env SUPPORTKIT_MODEL; "provider:model" or "fake:rules"
    supportkit_demo_mode: bool = False  # env SUPPORTKIT_DEMO_MODE; enables demo-only /chat endpoints
    # env SUPPORTKIT_DEMO_PREVERIFY; DEMO ONLY: lets X-Demo-Customer-Id create an account-level identity link
    supportkit_demo_preverify: bool = False
    # Process-level until the Phase 2 shop config exists.
    supportkit_identity_grant: Literal["order", "account"] = "order"  # env SUPPORTKIT_IDENTITY_GRANT
    supportkit_identity_phone_match: Literal["last4", "full"] = "last4"  # env SUPPORTKIT_IDENTITY_PHONE_MATCH
    supportkit_identity_max_failed_per_hour: int = 5  # env SUPPORTKIT_IDENTITY_MAX_FAILED_PER_HOUR

    @property
    def sqlalchemy_url(self) -> str:
        """Same DSN, with the psycopg 3 driver that SQLAlchemy/Alembic need."""
        url = self.database_url
        for prefix in ("postgresql://", "postgres://"):
            if url.startswith(prefix):
                return "postgresql+psycopg://" + url[len(prefix):]
        return url


@lru_cache
def get_settings() -> Settings:
    return Settings()
