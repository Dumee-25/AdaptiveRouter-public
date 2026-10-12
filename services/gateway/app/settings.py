"""Runtime configuration, read from environment variables."""

from typing import Literal

from pydantic import AnyHttpUrl, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Gateway settings.

    The ``dev_upstream_*`` settings belong to the development-only pass-through
    (``app/dev_upstream.py``). They are operator configuration: a request can
    never choose where the gateway connects.
    """

    model_config = SettingsConfigDict(frozen=True, extra="ignore")

    # The development pass-through is only mounted when this is "development".
    app_env: Literal["development", "staging", "production"] = "development"

    dev_upstream_base_url: AnyHttpUrl = AnyHttpUrl("http://mock-llm:8090")
    # The model id sent upstream in place of the client's "tenax/auto".
    dev_upstream_model: str = "mock-llm-1"
    dev_upstream_connect_timeout_seconds: float = Field(default=2.0, gt=0)
    dev_upstream_timeout_seconds: float = Field(default=30.0, gt=0)
