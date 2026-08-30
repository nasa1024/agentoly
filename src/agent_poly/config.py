from __future__ import annotations

import ipaddress
import re
from enum import StrEnum
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class RuntimeMode(StrEnum):
    READ_ONLY = "READ_ONLY"
    SHADOW = "SHADOW"


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    SHADOW = "shadow"


class ProcessRole(StrEnum):
    API = "api"
    RUNTIME = "runtime"
    WORKER = "worker"
    MIGRATE = "migrate"


class Settings(BaseSettings):
    """Fail-closed process configuration.

    LIVE is intentionally not a valid runtime value in this repository. A future LIVE adapter
    must add a separate feature and acceptance boundary rather than being enabled by an env typo.
    """

    model_config = SettingsConfigDict(
        env_prefix="AGENT_POLY_",
        case_sensitive=False,
        extra="ignore",
    )

    env: Environment = Environment.DEVELOPMENT
    mode: RuntimeMode = RuntimeMode.SHADOW
    process_role: ProcessRole = ProcessRole.API
    containerized: bool = False
    database_url: str = "postgresql://agent_poly_app:agent-poly-local@postgres/agent_poly"
    database_url_file: Path | None = None
    control_token_file: Path | None = None
    policy_public_key_file: Path | None = None
    rotation_policy_file: Path | None = None
    api_base_url: str = "http://127.0.0.1:8820"
    frontend_origin: str = "http://127.0.0.1:3820"
    polymarket_clob_base_url: str = "https://clob.polymarket.com"
    # Optional proposal-only bridge to poly-provider. It is deliberately disabled by default and
    # carries neither the provider's operator password nor any order/lifecycle/risk authority.
    poly_provider_proposal_enabled: bool = False
    poly_provider_base_url: str = "http://127.0.0.1:8000"
    poly_provider_proposal_hmac_secret_file: Path | None = None
    poly_provider_proposal_policy_sha256: str = ""
    poly_provider_proposal_timeout_seconds: float = Field(default=10.0, ge=1.0, le=30.0)

    model_provider: str = ""
    model_name: str = ""
    model_base_url: str = ""
    model_api_key_file: Path | None = None
    model_reasoning_effort: Literal["none", "low", "medium", "high", "xhigh", "max"] | None = None
    model_timeout_seconds: float = Field(default=45.0, ge=1.0, le=45.0)
    model_max_output_tokens: int = Field(default=1200, ge=1, le=1200)
    allow_fake_model: bool = False

    agent_enabled: bool = False
    agent_interval_minutes: int = Field(default=45, ge=45)
    agent_max_jobs_24h: int = Field(default=12, ge=1, le=12)
    market_scan_interval_seconds: int = Field(default=2700, ge=300)
    market_scan_timeout_seconds: float = Field(default=20.0, ge=1.0, le=110.0)
    market_scan_retry_base_seconds: int = Field(default=30, ge=5, le=300)
    market_scan_retry_max_seconds: int = Field(default=300, ge=5, le=300)
    market_scan_max_pages: int = Field(default=12, ge=1, le=12)
    market_scan_book_concurrency: int = Field(default=8, ge=1, le=8)
    proposal_ttl_seconds: int = Field(default=600, ge=60, le=600)
    candidate_max_age_seconds: int = Field(default=300, ge=30, le=300)
    shadow_geo_allowed: bool = False
    shadow_execution_enabled: bool = False
    book_poll_interval_seconds: int = Field(default=5, ge=1, le=30)
    book_poll_concurrency: int = Field(default=4, ge=1, le=8)
    book_poll_batch_timeout_seconds: float = Field(default=8.0, ge=1.0, le=20.0)
    shadow_book_max_age_seconds: int = Field(default=10, ge=1, le=60)

    build_sha: str = "development"
    decision_policy_hash: str = "development"
    risk_policy_hash: str = "development"
    model_contract_hash: str = "development"
    log_level: str = "INFO"

    writer_lease_seconds: int = Field(default=30, ge=10, le=120)
    worker_lease_seconds: int = Field(default=120, ge=90, le=300)
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8820, ge=1024, le=65535)
    runtime_poll_seconds: float = Field(default=2.0, ge=0.25, le=30.0)

    @field_validator(
        "build_sha",
        "decision_policy_hash",
        "risk_policy_hash",
        "model_contract_hash",
    )
    @classmethod
    def non_empty_binding(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("policy binding values must not be blank")
        return value.strip()

    @field_validator("poly_provider_base_url")
    @classmethod
    def provider_base_url(cls, value: str) -> str:
        normalized = value.strip().rstrip("/")
        parsed = urlsplit(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("poly-provider base URL must use http or https")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("poly-provider base URL must not contain userinfo")
        if parsed.query or parsed.fragment:
            raise ValueError("poly-provider base URL must not contain query or fragment")
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("poly-provider base URL has an invalid port") from exc
        if port is None:
            port = 80 if parsed.scheme == "http" else 443
        hostname = parsed.hostname.rstrip(".").lower()
        loopback = hostname == "localhost"
        if not loopback:
            try:
                loopback = ipaddress.ip_address(hostname).is_loopback
            except ValueError:
                loopback = False
        if parsed.scheme == "http" and not loopback:
            raise ValueError("non-loopback poly-provider base URL must use https")
        return normalized

    @field_validator("poly_provider_proposal_policy_sha256")
    @classmethod
    def provider_policy_hash(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("poly-provider proposal policy must not contain whitespace")
        if value and re.fullmatch(r"[0-9a-f]{64}", value) is None:
            raise ValueError("poly-provider proposal policy must be lowercase SHA-256 hex")
        return value

    @model_validator(mode="after")
    def validate_shadow_runtime(self) -> Settings:
        if self.market_scan_retry_max_seconds < self.market_scan_retry_base_seconds:
            raise ValueError("market scan retry max must be at least the retry base")
        if self.book_poll_batch_timeout_seconds >= self.writer_lease_seconds:
            raise ValueError("book poll batch timeout must be shorter than the writer lease")
        if self.market_scan_timeout_seconds + 5 > self.writer_lease_seconds:
            raise ValueError(
                "market scan timeout must leave at least 5 seconds of writer lease margin"
            )
        if self.poly_provider_proposal_enabled:
            if self.process_role is not ProcessRole.RUNTIME:
                raise ValueError("only the deterministic runtime may publish provider proposals")
            missing_provider = []
            if self.poly_provider_proposal_hmac_secret_file is None:
                missing_provider.append("poly_provider_proposal_hmac_secret_file")
            if not self.poly_provider_proposal_policy_sha256:
                missing_provider.append("poly_provider_proposal_policy_sha256")
            if missing_provider:
                raise ValueError(
                    "poly-provider proposal enabled but settings missing: "
                    + ", ".join(missing_provider)
                )
        if self.env is Environment.SHADOW:
            allowed_hosts = {"127.0.0.1", "localhost", "::1"}
            if self.containerized:
                allowed_hosts.add("0.0.0.0")  # noqa: S104 - host publish remains loopback-only
            if self.process_role is ProcessRole.API and self.api_host not in allowed_hosts:
                raise ValueError("shadow API must bind to loopback")
            if self.process_role is ProcessRole.API and self.control_token_file is None:
                raise ValueError("shadow API requires a control token file")
            if self.process_role is ProcessRole.RUNTIME and self.policy_public_key_file is None:
                raise ValueError("shadow runtime requires a policy public key file")
            if self.process_role is ProcessRole.RUNTIME and self.rotation_policy_file is None:
                raise ValueError("shadow runtime requires a signed rotation policy file")
            if self.process_role is ProcessRole.RUNTIME and self.shadow_execution_enabled:
                if not self.shadow_geo_allowed:
                    raise ValueError("shadow execution requires explicit geo allowance")
                if self.shadow_book_max_age_seconds < self.book_poll_interval_seconds:
                    raise ValueError("shadow book max age must cover at least one polling interval")
        if self.agent_enabled and self.process_role is ProcessRole.WORKER:
            missing = []
            if not self.model_provider:
                missing.append("model_provider")
            if not self.model_name:
                missing.append("model_name")
            if self.model_provider != "fake" and not self.model_base_url:
                missing.append("model_base_url")
            if self.model_provider != "fake" and self.model_api_key_file is None:
                missing.append("model_api_key_file")
            if self.model_provider == "fake" and not self.allow_fake_model:
                missing.append("allow_fake_model")
            if missing:
                raise ValueError(f"agent enabled but model settings missing: {', '.join(missing)}")
        return self

    def resolved_database_url(self) -> str:
        if self.database_url_file is not None:
            return self.read_secret(self.database_url_file, name="database URL")
        return self.database_url

    @staticmethod
    def read_secret(path: Path | None, *, name: str) -> str:
        if path is None:
            raise RuntimeError(f"{name} secret file is not configured")
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise RuntimeError(f"unable to read {name} secret file") from exc
        if not value:
            raise RuntimeError(f"{name} secret file is empty")
        return value


def get_settings() -> Settings:
    return Settings()
