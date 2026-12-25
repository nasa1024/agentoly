from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from agent_poly.application.records import (
    AgentJob,
    AgentProposalRecord,
    IdempotentResponse,
    KillSwitchState,
    RotationIntentRecord,
)
from agent_poly.domain.models import (
    FrozenCandidateSnapshot,
    ManagedOrder,
    MarketCandidate,
    StrategyState,
)
from agent_poly.domain.policy import SignedRotationPolicy


class ControlRepository(Protocol):
    async def ping(self) -> bool: ...

    async def create_agent_job(
        self,
        *,
        snapshot: FrozenCandidateSnapshot,
        requested_by: str,
        idempotency_key: str,
        now: datetime,
        max_jobs_since: datetime,
        max_jobs: int,
    ) -> tuple[AgentJob, bool]: ...

    async def list_agent_jobs(self, *, limit: int = 100) -> list[AgentJob]: ...

    async def list_agent_proposals(self, *, limit: int = 100) -> list[AgentProposalRecord]: ...

    async def get_agent_proposal(self, *, proposal_id: UUID) -> AgentProposalRecord | None: ...

    async def get_latest_snapshot(self) -> FrozenCandidateSnapshot | None: ...

    async def list_markets(self, *, limit: int = 100) -> list[MarketCandidate]: ...

    async def list_strategy_states(self) -> tuple[StrategyState, ...]: ...

    async def read_runtime_state(self) -> dict[str, Any]: ...

    async def list_orders(self, *, limit: int = 100) -> list[dict[str, Any]]: ...

    async def list_positions(self, *, limit: int = 100) -> list[dict[str, Any]]: ...

    async def accounting_summary(self) -> dict[str, Any]: ...

    async def list_risk_events(self, *, limit: int = 100) -> list[dict[str, Any]]: ...

    async def list_audit(self, *, limit: int = 100) -> list[dict[str, Any]]: ...

    async def list_rotation_intents(self, *, limit: int = 100) -> list[dict[str, Any]]: ...

    async def policy_view(self, *, now: datetime) -> dict[str, Any] | None: ...

    async def get_kill_switch(self) -> KillSwitchState: ...

    async def set_kill_switch(
        self,
        *,
        engaged: bool,
        expected_revision: int,
        reason: str,
        actor: str,
        now: datetime,
    ) -> KillSwitchState | None: ...

    async def can_clear_kill_switch(self) -> tuple[bool, tuple[str, ...]]: ...

    async def set_strategy_lifecycle(
        self,
        *,
        strategy_id: UUID,
        lifecycle: str,
        expected_revision: int,
        now: datetime,
    ) -> bool: ...

    async def get_idempotent_response(
        self, *, scope: str, key: str, request_sha256: str, now: datetime
    ) -> IdempotentResponse | None: ...

    async def put_idempotent_response(
        self,
        *,
        scope: str,
        key: str,
        request_sha256: str,
        response: IdempotentResponse,
        expires_at: datetime,
    ) -> None: ...

    async def append_audit(
        self,
        *,
        actor: str,
        action: str,
        entity_type: str,
        entity_id: str,
        result: str,
        request_id: str | None,
        details: dict[str, Any],
        now: datetime,
    ) -> None: ...


class WorkerRepository(Protocol):
    async def claim_agent_job(
        self, *, worker_id: str, now: datetime, lease_seconds: int
    ) -> AgentJob | None: ...

    async def complete_agent_job(
        self,
        *,
        job_id: UUID,
        lease_token: UUID,
        proposal: AgentProposalRecord,
        now: datetime,
    ) -> bool: ...

    async def hold_agent_job(
        self,
        *,
        job_id: UUID,
        lease_token: UUID,
        reason: str,
        now: datetime,
    ) -> bool: ...

    async def provider_cooldown_until(
        self, *, provider: str, model_name: str
    ) -> datetime | None: ...

    async def set_provider_cooldown(
        self,
        *,
        provider: str,
        model_name: str,
        cooldown_until: datetime,
        reason: str,
    ) -> None: ...


class RuntimeRepository(Protocol):
    async def publish_market_snapshot(
        self, *, snapshot: FrozenCandidateSnapshot, writer_fence: int
    ) -> None: ...

    async def list_markets(self, *, limit: int = 100) -> list[MarketCandidate]: ...

    async def list_strategy_states(self) -> tuple[StrategyState, ...]: ...

    async def read_runtime_state(self) -> dict[str, Any]: ...

    async def get_kill_switch(self) -> KillSwitchState: ...

    async def accounting_summary(self) -> dict[str, Any]: ...

    async def list_positions(self, *, limit: int = 100) -> list[dict[str, Any]]: ...

    async def list_managed_orders(self) -> tuple[ManagedOrder, ...]: ...

    async def put_managed_order(self, order: ManagedOrder) -> None: ...

    async def set_account_unknown(
        self, *, reason: str, now: datetime, writer_fence: int
    ) -> None: ...

    async def initialize_shadow_accounting(
        self, *, initial_cash_pusd: object, now: datetime, writer_fence: int
    ) -> None: ...

    async def reserve(self, intent_id: str, amount: object) -> bool: ...

    async def release(self, intent_id: str) -> None: ...

    async def put_shadow_order(self, order: Any) -> None: ...

    async def get_shadow_order_by_platform_id(self, platform_order_id: str) -> Any: ...

    async def put_shadow_fill(self, fill: Any) -> None: ...

    async def commit_shadow_submit(
        self,
        *,
        order: ManagedOrder,
        shadow_order: Any,
        now: datetime,
        writer_fence: int,
    ) -> ManagedOrder: ...

    async def commit_shadow_submit_pair(
        self,
        *,
        orders: tuple[ManagedOrder, ManagedOrder],
        shadow_orders: tuple[Any, Any],
        now: datetime,
        writer_fence: int,
    ) -> tuple[ManagedOrder, ManagedOrder]: ...

    async def commit_shadow_cancel(
        self,
        *,
        order: ManagedOrder,
        shadow_order: Any,
        now: datetime,
        writer_fence: int,
    ) -> ManagedOrder: ...

    async def apply_shadow_fill(
        self,
        *,
        order: ManagedOrder,
        fill: Any,
        book: Any,
        now: datetime,
        writer_fence: int,
        sibling_cancellations: tuple[tuple[ManagedOrder, Any], ...] = (),
    ) -> ManagedOrder | None: ...

    async def stop_flat_close_only_strategies(self, *, writer_fence: int, now: datetime) -> int: ...

    async def acquire_writer_lease(
        self, *, lease_name: str, holder_id: str, now: datetime, lease_seconds: int
    ) -> int | None: ...

    async def renew_writer_lease(
        self,
        *,
        lease_name: str,
        holder_id: str,
        fence_token: int,
        now: datetime,
        lease_seconds: int,
    ) -> bool: ...

    async def heartbeat_runtime(
        self, *, holder_id: str, fence_token: int, now: datetime, last_error: str | None
    ) -> bool: ...

    async def latest_pending_intent(self) -> RotationIntentRecord | None: ...

    async def active_policy(self, *, now: datetime) -> SignedRotationPolicy | None: ...

    async def install_policy(
        self, *, signed_policy: SignedRotationPolicy, signature_valid: bool
    ) -> None: ...

    async def pending_proposal(self, *, now: datetime) -> AgentProposalRecord | None: ...

    async def get_agent_proposal(self, *, proposal_id: UUID) -> AgentProposalRecord | None: ...

    async def job_snapshot(self, *, job_id: UUID) -> FrozenCandidateSnapshot | None: ...

    async def record_proposal_validation(
        self,
        *,
        proposal_id: UUID,
        status: str,
        policy_sha256: str | None,
        reasons: tuple[str, ...],
        intent: RotationIntentRecord | None,
    ) -> None: ...

    async def apply_rotation_intent(
        self, *, intent_id: UUID, base_capital_pusd: object, now: datetime
    ) -> bool: ...


class ProviderPublicationRepository(Protocol):
    """Persistence required by the explicit, operator-triggered Provider bridge."""

    async def get_agent_proposal(self, *, proposal_id: UUID) -> AgentProposalRecord | None: ...

    async def pin_idempotent_request(
        self,
        *,
        scope: str,
        key: str,
        request_sha256: str,
        expires_at: datetime,
    ) -> bool:
        """Durably pin a key to one request without recording a terminal response."""
        ...

    async def get_idempotent_response(
        self, *, scope: str, key: str, request_sha256: str, now: datetime
    ) -> IdempotentResponse | None: ...

    async def put_idempotent_response(
        self,
        *,
        scope: str,
        key: str,
        request_sha256: str,
        response: IdempotentResponse,
        expires_at: datetime,
    ) -> None: ...
