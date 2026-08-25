from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import Field, field_validator

from agent_poly.domain.enums import AgentDecision, IntentStatus, JobStatus, Lifecycle
from agent_poly.domain.models import DecimalModel, FrozenCandidateSnapshot, StrictModel
from agent_poly.domain.types import require_utc


class AgentJob(StrictModel):
    job_id: UUID
    snapshot: FrozenCandidateSnapshot
    snapshot_sha256: str
    status: JobStatus
    requested_by: str
    idempotency_key: str
    lease_token: UUID | None = None
    leased_by: str | None = None
    leased_until: datetime | None = None
    attempt_count: int = 0
    hold_reason: str | None = None
    created_at: datetime
    completed_at: datetime | None = None

    @field_validator("leased_until", "created_at", "completed_at")
    @classmethod
    def utc_fields(cls, value: datetime | None, info: object) -> datetime | None:
        return (
            None if value is None else require_utc(value, field=getattr(info, "field_name", "time"))
        )


class AgentProposalRecord(DecimalModel):
    proposal_id: UUID
    job_id: UUID
    decision: AgentDecision
    target_condition_ids: tuple[str, ...] = Field(max_length=3)
    rationale_by_condition: dict[str, str]
    portfolio_rationale: str
    confidence: Decimal = Field(ge=0, le=1)
    risk_notes: tuple[str, ...]
    snapshot_sha256: str
    model_contract_sha256: str
    provider: str
    model_name: str
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    estimated_cost_usd: Decimal | None = Field(default=None, ge=0)
    generated_at: datetime
    expires_at: datetime
    validation_status: str = "PENDING"
    validation_policy_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    rejection_reasons: tuple[str, ...] = ()

    @field_validator("generated_at", "expires_at")
    @classmethod
    def proposal_times(cls, value: datetime, info: object) -> datetime:
        return require_utc(value, field=getattr(info, "field_name", "time"))


class RotationIntentRecord(StrictModel):
    intent_id: UUID
    proposal_id: UUID
    policy_id: str
    target_condition_ids: tuple[str, ...]
    additions: tuple[str, ...]
    removals: tuple[str, ...]
    close_only: tuple[str, ...]
    status: IntentStatus
    rejection_reasons: tuple[str, ...] = ()
    created_at: datetime
    applied_at: datetime | None = None


class KillSwitchState(StrictModel):
    engaged: bool
    revision: int = Field(ge=0)
    reason: str | None = None
    actor: str | None = None
    updated_at: datetime


class RuntimeState(StrictModel):
    mode: str
    started_at: datetime | None
    heartbeat_at: datetime | None
    writer_fence: int
    account_state: str
    positions_generation: int
    open_orders_generation: int
    cash_generation: int
    last_error: str | None
    updated_at: datetime


class StrategyRecord(DecimalModel):
    strategy_id: UUID
    condition_id: str
    owner: str
    lifecycle: Lifecycle
    allocated_capital_pusd: Decimal
    expected_daily_pusd: Decimal
    revision: int
    stopped_at: datetime | None
    created_at: datetime
    updated_at: datetime


class IdempotentResponse(StrictModel):
    status_code: int
    body: dict[str, Any]
