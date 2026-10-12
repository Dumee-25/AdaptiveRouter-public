"""The deployment catalog: which upstreams the gateway may call.

Phase 1 reads a JSON file (not YAML, so nothing can deserialize into an
executable object). It is operator configuration, validated at startup: a bad
file stops the gateway from starting rather than failing a request later.

``tenax/auto`` and ``tenax/<task-class>`` resolve to ``default_alias`` for now.
Choosing among deployments is the AdaptiveRouter's job and arrives in Phase 2.
Credentials are never in the file: an entry names an environment variable.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.providers.base import Capabilities, Deployment
from app.security.egress import EgressError, parse_allowed_hosts, validate_upstream_url
from app.settings import Settings

# Lowercase, no slash: an alias can never collide with the reserved tenax/ namespace.
ALIAS_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,62}$"


class CatalogError(Exception):
    """The catalog file is missing, malformed, or asks for something not permitted."""


class CapabilitiesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat: bool = False
    streaming: bool = False
    stream_usage: bool = False
    system_messages: bool = False
    developer_role: bool = False


class DeploymentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alias: str = Field(pattern=ALIAS_PATTERN)
    provider_type: Literal["openai_compatible"]
    base_url: AnyHttpUrl
    model: str = Field(min_length=1)
    capabilities: CapabilitiesConfig
    # Name of the environment variable holding the upstream credential.
    api_key_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]*$")
    connect_timeout_seconds: float | None = Field(default=None, gt=0)
    first_byte_timeout_seconds: float | None = Field(default=None, gt=0)
    stream_idle_timeout_seconds: float | None = Field(default=None, gt=0)
    request_deadline_seconds: float | None = Field(default=None, gt=0)


class CatalogConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_alias: str
    deployments: list[DeploymentConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_aliases(self) -> "CatalogConfig":
        aliases = [deployment.alias for deployment in self.deployments]
        duplicates = sorted({alias for alias in aliases if aliases.count(alias) > 1})
        if duplicates:
            raise ValueError(f"duplicate aliases: {', '.join(duplicates)}")
        if self.default_alias not in aliases:
            raise ValueError(f"default_alias {self.default_alias!r} is not a deployment alias")
        return self


@dataclass(frozen=True, slots=True)
class Catalog:
    deployments: tuple[Deployment, ...]
    default: Deployment

    def get(self, alias: str) -> Deployment | None:
        for deployment in self.deployments:
            if deployment.alias == alias:
                return deployment
        return None


def build_catalog(
    config: CatalogConfig, *, settings: Settings, environ: Mapping[str, str] | None = None
) -> Catalog:
    environ = os.environ if environ is None else environ
    allowed_hosts = parse_allowed_hosts(settings.upstream_allowed_hosts)

    deployments: list[Deployment] = []
    for entry in config.deployments:
        url = str(entry.base_url)
        try:
            validate_upstream_url(
                url, allowed_hosts=allowed_hosts, require_https=settings.upstream_require_https
            )
        except EgressError as exc:
            raise CatalogError(f"deployment {entry.alias!r}: {exc}") from exc

        api_key: str | None = None
        if entry.api_key_env is not None:
            api_key = environ.get(entry.api_key_env) or None
            if api_key is None:
                raise CatalogError(
                    f"deployment {entry.alias!r}: environment variable "
                    f"{entry.api_key_env} is not set"
                )

        connect = entry.connect_timeout_seconds or settings.upstream_connect_timeout_seconds
        first_byte = (
            entry.first_byte_timeout_seconds or settings.upstream_first_byte_timeout_seconds
        )
        deadline = entry.request_deadline_seconds or settings.request_deadline_seconds
        # SPEC.md section 9.3: the timeout budget must be consistent. A first-byte
        # allowance longer than the overall deadline could never take effect.
        if not connect < first_byte <= deadline:
            raise CatalogError(
                f"deployment {entry.alias!r}: timeouts must satisfy connect < first byte <= "
                f"request deadline, got {connect} / {first_byte} / {deadline} seconds"
            )

        deployments.append(
            Deployment(
                alias=entry.alias,
                provider_type=entry.provider_type,
                base_url=url,
                model=entry.model,
                capabilities=Capabilities(**entry.capabilities.model_dump()),
                connect_timeout_seconds=connect,
                first_byte_timeout_seconds=first_byte,
                stream_idle_timeout_seconds=entry.stream_idle_timeout_seconds
                or settings.upstream_stream_idle_timeout_seconds,
                request_deadline_seconds=deadline,
                api_key=api_key,
            )
        )

    default = next(d for d in deployments if d.alias == config.default_alias)
    return Catalog(deployments=tuple(deployments), default=default)


def load_catalog(
    path: Path, *, settings: Settings, environ: Mapping[str, str] | None = None
) -> Catalog:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CatalogError(f"cannot read the deployment catalog {path}: {exc.strerror}") from exc
    try:
        config = CatalogConfig.model_validate_json(text)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
        raise CatalogError(f"invalid deployment catalog {path}: {problems}") from exc
    return build_catalog(config, settings=settings, environ=environ)
