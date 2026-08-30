from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from agent_poly.application.records import (
    AgentJob,
    AgentProposalRecord,
    IdempotentResponse,
    KillSwitchState,
    RotationIntentRecord,
)
from agent_poly.domain.enums import IntentStatus, JobStatus, Lifecycle, OrderSide, OrderStatus
from agent_poly.domain.models import (
    FrozenCandidateSnapshot,
    ManagedOrder,
    MarketCandidate,
    StrategyState,
)
from agent_poly.domain.policy import SignedRotationPolicy
from agent_poly.domain.types import require_utc


class InMemoryRepository:
    """Deterministic test/development adapter with transaction-like critical sections."""

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._lock = asyncio.Lock()
        # Deterministic tests use the caller's simulated `now` by default. A test exercising
        # wall-clock lease expiry can inject a UTC clock; PostgreSQL always uses database time.
        self._clock = clock
        self.jobs: dict[UUID, AgentJob] = {}
        self.proposals: dict[UUID, AgentProposalRecord] = {}
        self.markets: dict[str, MarketCandidate] = {}
        self.strategies: dict[str, StrategyState] = {}
        self.cooldowns: dict[tuple[str, str], datetime] = {}
        self.idempotency: dict[tuple[str, str], tuple[str, IdempotentResponse, datetime]] = {}
        self.audits: list[dict[str, Any]] = []
        self.kill_switch = KillSwitchState(
            engaged=False,
            revision=0,
            updated_at=datetime.now(UTC),
        )
        self.snapshot: FrozenCandidateSnapshot | None = None
        # Keep immutable snapshot lineage in insertion order. ``markets`` remains only the
        # mutable current projection used by runtime admission/listing paths.
        self.market_snapshots: dict[str, FrozenCandidateSnapshot] = {}
        self.writer_leases: dict[str, tuple[str, int, datetime]] = {}
        self.runtime_heartbeat: dict[str, Any] = {}
        self.pending_intents: list[RotationIntentRecord] = []
        self.signed_policy: SignedRotationPolicy | None = None
        self.runtime_state: dict[str, Any] = {
            "mode": "SHADOW",
            "started_at": None,
            "heartbeat_at": None,
            "writer_fence": 0,
            "account_state": "HEALTHY",
            "positions_generation": 0,
            "open_orders_generation": 0,
            "cash_generation": 0,
            "last_error": None,
            "updated_at": datetime.now(UTC),
        }
        self.orders: list[dict[str, Any]] = []
        self.managed_orders: dict[str, ManagedOrder] = {}
        self.positions: list[dict[str, Any]] = []
        self.risk_events: list[dict[str, Any]] = []
        self.shadow_orders: dict[str, Any] = {}
        self.shadow_fills: list[Any] = []
        self.outbox: list[dict[str, Any]] = []
        self.loss_reservations: dict[str, Any] = {}
        self.accounting_snapshot: dict[str, Any] | None = None
        self.book_generations: set[tuple[str, str]] = set()

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        return None

    async def seed_snapshot(self, snapshot: FrozenCandidateSnapshot) -> None:
        async with self._lock:
            existing = self.market_snapshots.get(snapshot.snapshot_id)
            if existing is not None:
                if existing != snapshot or existing.sha256() != snapshot.sha256():
                    raise RuntimeError("MARKET_SNAPSHOT_ID_CONFLICT")
                return
            self.market_snapshots[snapshot.snapshot_id] = snapshot
            self.snapshot = snapshot
            self.markets = {item.condition_id: item for item in snapshot.candidates}

    async def publish_market_snapshot(
        self, *, snapshot: FrozenCandidateSnapshot, writer_fence: int
    ) -> None:
        await self.replace_markets(snapshot=snapshot, writer_fence=writer_fence)

    async def replace_markets(
        self, *, snapshot: FrozenCandidateSnapshot, writer_fence: int
    ) -> None:
        async with self._lock:
            self._require_writer_fence(
                writer_fence=writer_fence,
                now=snapshot.generated_at,
            )
            existing = self.market_snapshots.get(snapshot.snapshot_id)
            if existing is not None:
                if existing != snapshot or existing.sha256() != snapshot.sha256():
                    raise RuntimeError("MARKET_SNAPSHOT_ID_CONFLICT")
                return
            self.market_snapshots[snapshot.snapshot_id] = snapshot
            self.snapshot = snapshot
            self.markets = {item.condition_id: item for item in snapshot.candidates}

    async def create_agent_job(
        self,
        *,
        snapshot: FrozenCandidateSnapshot,
        requested_by: str,
        idempotency_key: str,
        now: datetime,
        max_jobs_since: datetime,
        max_jobs: int,
    ) -> tuple[AgentJob, bool]:
        now = require_utc(now, field="now")
        async with self._lock:
            for job in self.jobs.values():
                if job.idempotency_key == idempotency_key:
                    return job, False
            recent = [job for job in self.jobs.values() if job.created_at >= max_jobs_since]
            if len(recent) >= max_jobs:
                raise RuntimeError("AGENT_JOB_BUDGET_EXHAUSTED")
            for job in recent:
                if job.snapshot_sha256 == snapshot.sha256():
                    return job, False
            job = AgentJob(
                job_id=uuid4(),
                snapshot=snapshot,
                snapshot_sha256=snapshot.sha256(),
                status=JobStatus.QUEUED,
                requested_by=requested_by,
                idempotency_key=idempotency_key,
                created_at=now,
            )
            self.jobs[job.job_id] = job
            self.snapshot = snapshot
            self.markets = {item.condition_id: item for item in snapshot.candidates}
            return job, True

    async def claim_agent_job(
        self, *, worker_id: str, now: datetime, lease_seconds: int
    ) -> AgentJob | None:
        now = require_utc(now, field="now")
        async with self._lock:
            candidates = sorted(self.jobs.values(), key=lambda item: item.created_at)
            for job in candidates:
                claimable = job.status is JobStatus.QUEUED or (
                    job.status is JobStatus.LEASED
                    and job.leased_until is not None
                    and job.leased_until < now
                )
                if not claimable:
                    continue
                claimed = job.model_copy(
                    update={
                        "status": JobStatus.LEASED,
                        "lease_token": uuid4(),
                        "leased_by": worker_id,
                        "leased_until": now + timedelta(seconds=lease_seconds),
                        "attempt_count": job.attempt_count + 1,
                    }
                )
                self.jobs[job.job_id] = claimed
                return claimed
            return None

    async def complete_agent_job(
        self,
        *,
        job_id: UUID,
        lease_token: UUID,
        proposal: AgentProposalRecord,
        now: datetime,
    ) -> bool:
        now = require_utc(now, field="now")
        async with self._lock:
            job = self.jobs.get(job_id)
            if job is None or job.status is not JobStatus.LEASED or job.lease_token != lease_token:
                return False
            self.jobs[job_id] = job.model_copy(
                update={
                    "status": JobStatus.COMPLETED,
                    "completed_at": now,
                    "leased_by": None,
                    "leased_until": None,
                }
            )
            self.proposals[proposal.proposal_id] = proposal
            return True

    async def hold_agent_job(
        self,
        *,
        job_id: UUID,
        lease_token: UUID,
        reason: str,
        now: datetime,
    ) -> bool:
        now = require_utc(now, field="now")
        async with self._lock:
            job = self.jobs.get(job_id)
            if job is None or job.status is not JobStatus.LEASED or job.lease_token != lease_token:
                return False
            self.jobs[job_id] = job.model_copy(
                update={
                    "status": JobStatus.HOLD,
                    "hold_reason": reason[:1000],
                    "completed_at": now,
                    "leased_by": None,
                    "leased_until": None,
                }
            )
            return True

    async def list_agent_jobs(self, *, limit: int = 100) -> list[AgentJob]:
        return sorted(self.jobs.values(), key=lambda item: item.created_at, reverse=True)[:limit]

    async def list_agent_proposals(self, *, limit: int = 100) -> list[AgentProposalRecord]:
        return sorted(self.proposals.values(), key=lambda item: item.generated_at, reverse=True)[
            :limit
        ]

    async def get_agent_proposal(self, *, proposal_id: UUID) -> AgentProposalRecord | None:
        return self.proposals.get(proposal_id)

    async def get_latest_snapshot(self) -> FrozenCandidateSnapshot | None:
        return self.snapshot

    async def list_markets(self, *, limit: int = 100) -> list[MarketCandidate]:
        return sorted(
            self.markets.values(),
            key=lambda item: (item.expected_daily_pusd, item.condition_id),
            reverse=True,
        )[:limit]

    async def list_strategy_states(self) -> tuple[StrategyState, ...]:
        return tuple(self.strategies.values())

    async def read_runtime_state(self) -> dict[str, Any]:
        return dict(self.runtime_state)

    async def list_orders(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return list(reversed(self.orders[-limit:]))

    async def list_positions(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return list(reversed(self.positions[-limit:]))

    async def accounting_summary(self) -> dict[str, Any]:
        return {
            "available": self.accounting_snapshot is not None,
            "snapshot": self.accounting_snapshot,
        }

    async def list_risk_events(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return list(reversed(self.risk_events[-limit:]))

    async def list_audit(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return list(reversed(self.audits[-limit:]))

    async def list_rotation_intents(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return [item.model_dump(mode="python") for item in reversed(self.pending_intents[-limit:])]

    async def policy_view(self, *, now: datetime) -> dict[str, Any] | None:
        if self.signed_policy is None:
            return None
        policy = self.signed_policy.policy
        return {
            "policy_id": policy.policy_id,
            "policy_sha256": policy.sha256(),
            "policy": policy.model_dump(mode="python"),
            "signature_valid": True,
            "valid_from": policy.valid_from,
            "valid_until": policy.valid_until,
            "active": policy.valid_from <= now <= policy.valid_until,
        }

    async def get_kill_switch(self) -> KillSwitchState:
        return self.kill_switch

    async def set_kill_switch(
        self,
        *,
        engaged: bool,
        expected_revision: int,
        reason: str,
        actor: str,
        now: datetime,
    ) -> KillSwitchState | None:
        async with self._lock:
            if expected_revision != self.kill_switch.revision:
                return None
            self.kill_switch = KillSwitchState(
                engaged=engaged,
                revision=expected_revision + 1,
                reason=reason,
                actor=actor,
                updated_at=require_utc(now, field="now"),
            )
            return self.kill_switch

    async def can_clear_kill_switch(self) -> tuple[bool, tuple[str, ...]]:
        reasons: list[str] = []
        if self.runtime_state["account_state"] != "HEALTHY":
            reasons.append("ACCOUNT_NOT_HEALTHY")
        if any(order.get("status") == "UNKNOWN" for order in self.orders):
            reasons.append("UNKNOWN_ORDERS_PRESENT")
        # Tests may explicitly set this proof after seeding a reconciliation snapshot.
        if not self.runtime_state.get("pnl_known", False):
            reasons.append("PNL_NOT_AUTHORITATIVE")
        return not reasons, tuple(reasons)

    async def set_strategy_lifecycle(
        self,
        *,
        strategy_id: UUID,
        lifecycle: str,
        expected_revision: int,
        now: datetime,
    ) -> bool:
        if lifecycle not in {"PAUSED", "CLOSE_ONLY"}:
            return False
        key = str(strategy_id)
        async with self._lock:
            strategy = self.strategies.get(key)
            if strategy is None:
                return False
            # StrategyState intentionally has no revision; tests use expected_revision zero.
            if expected_revision != 0:
                return False
            self.strategies[key] = strategy.model_copy(update={"lifecycle": Lifecycle(lifecycle)})
            return True

    async def provider_cooldown_until(self, *, provider: str, model_name: str) -> datetime | None:
        return self.cooldowns.get((provider, model_name))

    async def set_provider_cooldown(
        self,
        *,
        provider: str,
        model_name: str,
        cooldown_until: datetime,
        reason: str,
    ) -> None:
        del reason
        self.cooldowns[(provider, model_name)] = require_utc(cooldown_until, field="cooldown_until")

    async def acquire_writer_lease(
        self, *, lease_name: str, holder_id: str, now: datetime, lease_seconds: int
    ) -> int | None:
        now = require_utc(now, field="now")
        async with self._lock:
            current = self.writer_leases.get(lease_name)
            if current and current[0] != holder_id and current[2] >= now:
                return None
            # Every successful acquisition is a new writer epoch, even when a restarted or
            # concurrent process reuses the same holder_id. Renewal is the only operation that
            # preserves a fence token.
            fence = 1 if current is None else current[1] + 1
            self.writer_leases[lease_name] = (
                holder_id,
                fence,
                now + timedelta(seconds=lease_seconds),
            )
            if lease_name == "runtime-writer":
                # Publish the fence immediately, before the first heartbeat. This closes the
                # startup/takeover window while keeping liveness explicitly unproven until the
                # holder completes heartbeat_runtime().
                self.runtime_state.update(
                    {
                        "writer_fence": fence,
                        "heartbeat_at": None,
                        "updated_at": now,
                    }
                )
                self.runtime_heartbeat = {}
            return fence

    async def renew_writer_lease(
        self,
        *,
        lease_name: str,
        holder_id: str,
        fence_token: int,
        now: datetime,
        lease_seconds: int,
    ) -> bool:
        now = require_utc(now, field="now")
        async with self._lock:
            current = self.writer_leases.get(lease_name)
            if current is None or current[:2] != (holder_id, fence_token) or current[2] < now:
                return False
            self.writer_leases[lease_name] = (
                holder_id,
                fence_token,
                now + timedelta(seconds=lease_seconds),
            )
            return True

    async def heartbeat_runtime(
        self,
        *,
        holder_id: str,
        fence_token: int,
        now: datetime,
        last_error: str | None,
    ) -> bool:
        now = require_utc(now, field="now")
        async with self._lock:
            current = self.writer_leases.get("runtime-writer")
            if (
                current is None
                or current[:2] != (holder_id, fence_token)
                or current[2] < now
                or int(self.runtime_state["writer_fence"]) != fence_token
            ):
                return False
            self.runtime_heartbeat = {
                "holder_id": holder_id,
                "fence_token": fence_token,
                "heartbeat_at": now,
                "last_error": last_error,
            }
            self.runtime_state.update(
                {
                    "started_at": self.runtime_state["started_at"] or now,
                    "heartbeat_at": now,
                    "writer_fence": fence_token,
                    "last_error": last_error,
                    "updated_at": now,
                }
            )
            return True

    async def install_policy(
        self, *, signed_policy: SignedRotationPolicy, signature_valid: bool
    ) -> None:
        if not signature_valid:
            raise RuntimeError("ROTATION_POLICY_SIGNATURE_INVALID")
        self.signed_policy = signed_policy

    async def pending_proposal(self, *, now: datetime) -> AgentProposalRecord | None:
        proposals = sorted(self.proposals.values(), key=lambda item: item.generated_at)
        return next((item for item in proposals if item.validation_status == "PENDING"), None)

    async def job_snapshot(self, *, job_id: UUID) -> FrozenCandidateSnapshot | None:
        job = self.jobs.get(job_id)
        return None if job is None else job.snapshot

    async def record_proposal_validation(
        self,
        *,
        proposal_id: UUID,
        status: str,
        policy_sha256: str | None,
        reasons: tuple[str, ...],
        intent: RotationIntentRecord | None,
    ) -> None:
        proposal = self.proposals.get(proposal_id)
        if proposal is None or proposal.validation_status != "PENDING":
            return
        self.proposals[proposal_id] = proposal.model_copy(
            update={
                "validation_status": status,
                "validation_policy_sha256": policy_sha256,
                "rejection_reasons": reasons,
            }
        )
        if intent is not None:
            self.pending_intents.append(intent)

    async def latest_pending_intent(self) -> RotationIntentRecord | None:
        return next(
            (
                item
                for item in reversed(self.pending_intents)
                if item.status is IntentStatus.PENDING
            ),
            None,
        )

    async def apply_rotation_intent(
        self, *, intent_id: UUID, base_capital_pusd: object, now: datetime
    ) -> bool:
        for index, intent in enumerate(self.pending_intents):
            if intent.intent_id != intent_id or intent.status is not IntentStatus.PENDING:
                continue
            blocking = False
            for condition_id in intent.removals:
                for key, strategy in list(self.strategies.items()):
                    if (
                        strategy.condition_id != condition_id
                        or strategy.lifecycle is Lifecycle.STOPPED
                    ):
                        continue
                    if strategy.position_quantity > 0 or strategy.open_buy_quantity > 0:
                        self.strategies[key] = strategy.model_copy(
                            update={"lifecycle": Lifecycle.CLOSE_ONLY}
                        )
                        blocking = True
                    else:
                        self.strategies[key] = strategy.model_copy(
                            update={"lifecycle": Lifecycle.STOPPED, "stopped_at": now}
                        )
            if blocking:
                return False
            active = sum(
                strategy.lifecycle is not Lifecycle.STOPPED for strategy in self.strategies.values()
            )
            for condition_id in intent.additions:
                if active >= 3 or condition_id not in self.markets:
                    return False
                strategy_id = str(uuid4())
                self.strategies[strategy_id] = StrategyState(
                    strategy_id=strategy_id,
                    condition_id=condition_id,
                    lifecycle=Lifecycle.RUNNING,
                    allocated_capital_pusd=base_capital_pusd,
                    expected_daily_pusd=self.markets[condition_id].expected_daily_pusd,
                )
                active += 1
            self.pending_intents[index] = intent.model_copy(
                update={"status": IntentStatus.APPLIED, "applied_at": now}
            )
            return True
        return False

    async def active_policy(self, *, now: datetime) -> SignedRotationPolicy | None:
        if self.signed_policy is None:
            return None
        policy = self.signed_policy.policy
        return self.signed_policy if policy.valid_from <= now <= policy.valid_until else None

    async def get_idempotent_response(
        self, *, scope: str, key: str, request_sha256: str, now: datetime
    ) -> IdempotentResponse | None:
        item = self.idempotency.get((scope, key))
        if item is None or item[2] <= now:
            return None
        if item[0] != request_sha256:
            raise RuntimeError("IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST")
        return item[1]

    async def pin_idempotent_request(
        self,
        *,
        scope: str,
        key: str,
        request_sha256: str,
        expires_at: datetime,
    ) -> bool:
        """Atomically reserve a key for one request without inventing a success response."""

        marker = IdempotentResponse(status_code=102, body={"state": "CLAIMED"})
        expires = require_utc(expires_at, field="expires_at")
        async with self._lock:
            item = self.idempotency.setdefault(
                (scope, key),
                (request_sha256, marker, expires),
            )
            return (
                item[0] == request_sha256
                and item[1].status_code == 102
                and item[1].body == {"state": "CLAIMED"}
            )

    async def put_idempotent_response(
        self,
        *,
        scope: str,
        key: str,
        request_sha256: str,
        response: IdempotentResponse,
        expires_at: datetime,
    ) -> None:
        self.idempotency.setdefault(
            (scope, key),
            (request_sha256, response, require_utc(expires_at, field="expires_at")),
        )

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
    ) -> None:
        self.audits.append(
            {
                "actor": actor,
                "action": action,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "result": result,
                "request_id": request_id,
                "details": details,
                "created_at": require_utc(now, field="now"),
            }
        )

    async def put_shadow_order(self, order: Any) -> None:
        self.shadow_orders[order.platform_order_id] = order

    async def get_shadow_order_by_platform_id(self, platform_order_id: str) -> Any:
        return self.shadow_orders.get(platform_order_id)

    async def put_shadow_fill(self, fill: Any) -> None:
        self.shadow_fills.append(fill)

    def _require_writer_fence(self, *, writer_fence: int, now: datetime) -> None:
        lease = self.writer_leases.get("runtime-writer")
        lease_check_at = now
        if self._clock is not None:
            lease_check_at = max(now, require_utc(self._clock(), field="repository_clock"))
        if (
            int(self.runtime_state["writer_fence"]) != writer_fence
            or lease is None
            or lease[1] != writer_fence
            or lease[2] < lease_check_at
        ):
            raise RuntimeError("RUNTIME_WRITER_FENCE_LOST")

    def _require_shadow_buy_gates(self, orders: tuple[ManagedOrder, ...]) -> None:
        buy_orders = tuple(order for order in orders if order.intent.side is OrderSide.BUY)
        if not buy_orders:
            return
        if self.kill_switch.engaged:
            raise RuntimeError("SHADOW_SUBMIT_KILL_SWITCH_ENGAGED")
        if self.runtime_state.get("account_state") != "HEALTHY":
            raise RuntimeError("SHADOW_SUBMIT_ACCOUNT_NOT_HEALTHY")
        for order in buy_orders:
            strategy = next(
                (
                    current
                    for current in self.strategies.values()
                    if current.strategy_id == order.intent.strategy_id
                ),
                None,
            )
            if (
                strategy is None
                or strategy.lifecycle is not Lifecycle.RUNNING
                or strategy.condition_id != order.intent.condition_id
            ):
                raise RuntimeError("SHADOW_SUBMIT_STRATEGY_NOT_RUNNING")

    @staticmethod
    def _position_cost(positions: list[dict[str, Any]]) -> Decimal:
        return sum(
            (
                Decimal(str(item.get("quantity") or 0))
                * Decimal(str(item.get("average_cost_pusd") or 0))
                for item in positions
                if Decimal(str(item.get("quantity") or 0)) > 0
            ),
            Decimal("0"),
        )

    @staticmethod
    def _next_accounting_time(snapshot: dict[str, Any], now: datetime) -> datetime:
        captured_at = snapshot.get("captured_at")
        if isinstance(captured_at, datetime) and captured_at >= now:
            return captured_at + timedelta(microseconds=1)
        return now

    @staticmethod
    def _managed_payload(order: ManagedOrder) -> dict[str, Any]:
        payload = order.model_dump(mode="python")
        payload.update(
            {
                "local_order_id": order.local_order_id,
                "intent_id": order.intent.intent_id,
                "strategy_id": order.intent.strategy_id,
                "condition_id": order.intent.condition_id,
                "token_id": order.intent.token_id,
                "side": order.intent.side.value,
                "price": order.intent.price,
                "quantity": order.intent.quantity,
                "filled_quantity": order.filled_quantity,
                "reserved_loss_pusd": order.reservation_pusd,
                "status": order.status.value,
            }
        )
        return payload

    @staticmethod
    def _shadow_submit_shape_valid(*, order: ManagedOrder, shadow_order: Any) -> bool:
        return bool(
            order.status is OrderStatus.LIVE
            and order.platform_order_id
            and order.filled_quantity == 0
            and shadow_order.state == "LIVE"
            and shadow_order.platform_order_id == order.platform_order_id
            and shadow_order.intent == order.intent
            and shadow_order.remaining_quantity == order.intent.quantity
            and order.reservation_pusd
            == (order.intent.max_loss_pusd if order.intent.side is OrderSide.BUY else Decimal("0"))
        )

    @staticmethod
    def _same_shadow_identity(*, order: ManagedOrder, shadow_order: Any, existing: Any) -> bool:
        return bool(
            existing.shadow_order_id == shadow_order.shadow_order_id
            and existing.platform_order_id == order.platform_order_id
            and existing.intent == order.intent
        )

    def _shadow_submit_replay_complete(self, *, current: ManagedOrder, current_shadow: Any) -> bool:
        expected_shadow_state = {
            OrderStatus.LIVE: "LIVE",
            OrderStatus.PARTIAL: "PARTIAL",
            OrderStatus.FILLED: "FILLED",
            OrderStatus.CANCELLED: "CANCELLED",
        }.get(current.status)
        if expected_shadow_state != current_shadow.state:
            return False
        order_rows = [
            item
            for item in self.orders
            if item.get("local_order_id") == current.local_order_id
            and item.get("intent_id") == current.intent.intent_id
            and item.get("status") == current.status.value
            and item.get("reserved_loss_pusd") == current.reservation_pusd
        ]
        submit_events = [
            item
            for item in self.outbox
            if item.get("topic") == "shadow.order.submitted"
            and item.get("aggregate_id") == current.local_order_id
        ]
        if len(order_rows) != 1 or len(submit_events) != 1:
            return False
        reservation = self.loss_reservations.get(current.intent.intent_id)
        reservation_active = (
            current.intent.side is OrderSide.BUY
            and current.status in {OrderStatus.LIVE, OrderStatus.PARTIAL}
            and current.reservation_pusd > 0
        )
        if reservation_active:
            if reservation != current.reservation_pusd:
                return False
        elif reservation is not None:
            return False
        if self.accounting_snapshot is None:
            return False
        expected_exposure = sum(
            (Decimal(str(value)) for value in self.loss_reservations.values()),
            Decimal("0"),
        ) + self._position_cost(self.positions)
        return bool(
            Decimal(str(self.accounting_snapshot.get("total_exposure_pusd") or 0))
            == expected_exposure
            and int(self.runtime_state["open_orders_generation"])
            > current.intent.generations.open_orders
        )

    async def commit_shadow_submit(
        self,
        *,
        order: ManagedOrder,
        shadow_order: Any,
        now: datetime,
        writer_fence: int,
    ) -> ManagedOrder:
        """Atomically publish one simulated order and its loss reservation."""

        now = require_utc(now, field="now")
        async with self._lock:
            self._require_writer_fence(writer_fence=writer_fence, now=now)
            if not self._shadow_submit_shape_valid(order=order, shadow_order=shadow_order):
                raise RuntimeError("SHADOW_SUBMIT_INVALID")
            if order.intent.side is OrderSide.BUY:
                raise RuntimeError("SHADOW_BUY_PAIR_REQUIRED")

            managed_matches = [
                current
                for current in self.managed_orders.values()
                if current.local_order_id == order.local_order_id
                or current.intent.intent_id == order.intent.intent_id
                or current.platform_order_id == order.platform_order_id
            ]
            shadow_matches = [
                current
                for current in self.shadow_orders.values()
                if current.shadow_order_id == shadow_order.shadow_order_id
                or current.platform_order_id == shadow_order.platform_order_id
                or current.intent.intent_id == order.intent.intent_id
            ]
            if managed_matches or shadow_matches:
                if (
                    len(managed_matches) == 1
                    and len(shadow_matches) == 1
                    and managed_matches[0].local_order_id == order.local_order_id
                    and managed_matches[0].intent == order.intent
                    and managed_matches[0].platform_order_id == order.platform_order_id
                    and self._same_shadow_identity(
                        order=order,
                        shadow_order=shadow_order,
                        existing=shadow_matches[0],
                    )
                ):
                    if self._shadow_submit_replay_complete(
                        current=managed_matches[0],
                        current_shadow=shadow_matches[0],
                    ):
                        return managed_matches[0]
                    raise RuntimeError("SHADOW_SUBMIT_AGGREGATE_INCOMPLETE")
                raise RuntimeError("SHADOW_SUBMIT_IDEMPOTENCY_CONFLICT")

            self._require_shadow_buy_gates((order,))
            if (
                self.accounting_snapshot is None
                or self.accounting_snapshot.get("cash_pusd") is None
            ):
                raise RuntimeError("ACCOUNTING_EVIDENCE_MISSING")
            generations = order.intent.generations
            if (
                generations.positions != int(self.runtime_state["positions_generation"])
                or generations.open_orders != int(self.runtime_state["open_orders_generation"])
                or generations.cash != int(self.runtime_state["cash_generation"])
            ):
                raise RuntimeError("SNAPSHOT_GENERATION_STALE")
            next_reservations = dict(self.loss_reservations)
            if order.intent.side is OrderSide.BUY:
                if order.intent.intent_id in next_reservations:
                    raise RuntimeError("SHADOW_SUBMIT_IDEMPOTENCY_CONFLICT")
                cash = Decimal(str(self.accounting_snapshot["cash_pusd"]))
                reserved = sum(
                    (Decimal(str(value)) for value in next_reservations.values()),
                    Decimal("0"),
                )
                if cash - reserved < order.reservation_pusd:
                    raise RuntimeError("LOSS_BUDGET_RESERVATION_DENIED")
                next_reservations[order.intent.intent_id] = order.reservation_pusd

            next_orders = [
                item for item in self.orders if item.get("local_order_id") != order.local_order_id
            ]
            next_orders.append(self._managed_payload(order))
            next_accounting = dict(self.accounting_snapshot)
            next_accounting.update(
                {
                    "snapshot_id": str(uuid4()),
                    "total_exposure_pusd": sum(
                        (Decimal(str(value)) for value in next_reservations.values()),
                        Decimal("0"),
                    )
                    + self._position_cost(self.positions),
                    "captured_at": self._next_accounting_time(self.accounting_snapshot, now),
                    "evidence_hash": f"shadow-submit:{order.local_order_id}",
                }
            )
            next_outbox = [
                *self.outbox,
                {
                    "event_id": str(uuid4()),
                    "topic": "shadow.order.submitted",
                    "aggregate_id": order.local_order_id,
                    "payload": {
                        "platform_order_id": order.platform_order_id,
                        "shadow_order_id": shadow_order.shadow_order_id,
                        "writer_fence": writer_fence,
                    },
                    "created_at": now,
                },
            ]

            self.managed_orders[order.local_order_id] = order
            self.orders = next_orders
            self.shadow_orders[shadow_order.platform_order_id] = shadow_order
            self.loss_reservations = next_reservations
            self.accounting_snapshot = next_accounting
            self.outbox = next_outbox
            self.runtime_state["open_orders_generation"] += 1
            self.runtime_state["updated_at"] = now
            return order

    async def commit_shadow_submit_pair(
        self,
        *,
        orders: tuple[ManagedOrder, ManagedOrder],
        shadow_orders: tuple[Any, Any],
        now: datetime,
        writer_fence: int,
    ) -> tuple[ManagedOrder, ManagedOrder]:
        """Atomically publish both RUNNING BUY legs as one generation transition."""

        now = require_utc(now, field="now")
        async with self._lock:
            self._require_writer_fence(writer_fence=writer_fence, now=now)
            if any(
                not self._shadow_submit_shape_valid(order=order, shadow_order=shadow_order)
                for order, shadow_order in zip(orders, shadow_orders, strict=True)
            ):
                raise RuntimeError("SHADOW_SUBMIT_PAIR_INVALID")
            first, second = orders
            if (
                any(order.intent.side is not OrderSide.BUY for order in orders)
                or any(order.intent.lifecycle is not Lifecycle.RUNNING for order in orders)
                or first.intent.strategy_id != second.intent.strategy_id
                or first.intent.condition_id != second.intent.condition_id
                or first.intent.token_id == second.intent.token_id
                or first.intent.quantity != second.intent.quantity
                or first.intent.generations != second.intent.generations
                or len({order.local_order_id for order in orders}) != 2
                or len({order.intent.intent_id for order in orders}) != 2
                or len({order.platform_order_id for order in orders}) != 2
                or len({shadow_order.shadow_order_id for shadow_order in shadow_orders}) != 2
            ):
                raise RuntimeError("SHADOW_SUBMIT_PAIR_INVALID")

            local_ids = {order.local_order_id for order in orders}
            intent_ids = {order.intent.intent_id for order in orders}
            platform_ids = {order.platform_order_id for order in orders}
            shadow_ids = {order.shadow_order_id for order in shadow_orders}
            managed_matches = [
                current
                for current in self.managed_orders.values()
                if current.local_order_id in local_ids
                or current.intent.intent_id in intent_ids
                or current.platform_order_id in platform_ids
            ]
            shadow_matches = [
                current
                for current in self.shadow_orders.values()
                if current.shadow_order_id in shadow_ids
                or current.platform_order_id in platform_ids
                or current.intent.intent_id in intent_ids
            ]
            if managed_matches or shadow_matches:
                managed_by_local = {current.local_order_id: current for current in managed_matches}
                shadow_by_platform = {
                    current.platform_order_id: current for current in shadow_matches
                }
                exact = len(managed_matches) == 2 and len(shadow_matches) == 2
                replayed: list[ManagedOrder] = []
                for order, shadow_order in zip(orders, shadow_orders, strict=True):
                    current = managed_by_local.get(order.local_order_id)
                    current_shadow = shadow_by_platform.get(order.platform_order_id)
                    exact = bool(
                        exact
                        and current is not None
                        and current_shadow is not None
                        and current.intent == order.intent
                        and current.platform_order_id == order.platform_order_id
                        and self._same_shadow_identity(
                            order=order,
                            shadow_order=shadow_order,
                            existing=current_shadow,
                        )
                        and self._shadow_submit_replay_complete(
                            current=current,
                            current_shadow=current_shadow,
                        )
                    )
                    if current is not None:
                        replayed.append(current)
                pair_events = [
                    item
                    for item in self.outbox
                    if item.get("topic") == "shadow.order_pair.submitted"
                    and item.get("aggregate_id") == first.intent.strategy_id
                    and set(item.get("payload", {}).get("local_order_ids", ())) == local_ids
                ]
                if exact and len(pair_events) == 1 and len(replayed) == 2:
                    return replayed[0], replayed[1]
                raise RuntimeError("SHADOW_SUBMIT_PAIR_IDEMPOTENCY_CONFLICT")

            self._require_shadow_buy_gates(orders)
            if (
                self.accounting_snapshot is None
                or self.accounting_snapshot.get("cash_pusd") is None
            ):
                raise RuntimeError("ACCOUNTING_EVIDENCE_MISSING")
            generations = first.intent.generations
            if (
                generations.positions != int(self.runtime_state["positions_generation"])
                or generations.open_orders != int(self.runtime_state["open_orders_generation"])
                or generations.cash != int(self.runtime_state["cash_generation"])
            ):
                raise RuntimeError("SNAPSHOT_GENERATION_STALE")
            if any(intent_id in self.loss_reservations for intent_id in intent_ids):
                raise RuntimeError("SHADOW_SUBMIT_PAIR_IDEMPOTENCY_CONFLICT")

            next_reservations = dict(self.loss_reservations)
            total_reservation = sum(
                (order.reservation_pusd for order in orders),
                Decimal("0"),
            )
            cash = Decimal(str(self.accounting_snapshot["cash_pusd"]))
            reserved = sum(
                (Decimal(str(value)) for value in next_reservations.values()),
                Decimal("0"),
            )
            if cash - reserved < total_reservation:
                raise RuntimeError("LOSS_BUDGET_RESERVATION_DENIED")
            for order in orders:
                next_reservations[order.intent.intent_id] = order.reservation_pusd

            next_orders = [
                item for item in self.orders if item.get("local_order_id") not in local_ids
            ]
            next_orders.extend(self._managed_payload(order) for order in orders)
            next_accounting = dict(self.accounting_snapshot)
            next_accounting.update(
                {
                    "snapshot_id": str(uuid4()),
                    "total_exposure_pusd": sum(
                        (Decimal(str(value)) for value in next_reservations.values()),
                        Decimal("0"),
                    )
                    + self._position_cost(self.positions),
                    "captured_at": self._next_accounting_time(self.accounting_snapshot, now),
                    "evidence_hash": "shadow-submit-pair:" + ":".join(sorted(local_ids)),
                }
            )
            next_outbox = list(self.outbox)
            for order, shadow_order in zip(orders, shadow_orders, strict=True):
                next_outbox.append(
                    {
                        "event_id": str(uuid4()),
                        "topic": "shadow.order.submitted",
                        "aggregate_id": order.local_order_id,
                        "payload": {
                            "platform_order_id": order.platform_order_id,
                            "shadow_order_id": shadow_order.shadow_order_id,
                            "writer_fence": writer_fence,
                            "pair": True,
                        },
                        "created_at": now,
                    }
                )
            next_outbox.append(
                {
                    "event_id": str(uuid4()),
                    "topic": "shadow.order_pair.submitted",
                    "aggregate_id": first.intent.strategy_id,
                    "payload": {
                        "local_order_ids": sorted(local_ids),
                        "writer_fence": writer_fence,
                    },
                    "created_at": now,
                }
            )

            for order, shadow_order in zip(orders, shadow_orders, strict=True):
                self.managed_orders[order.local_order_id] = order
                self.shadow_orders[shadow_order.platform_order_id] = shadow_order
            self.orders = next_orders
            self.loss_reservations = next_reservations
            self.accounting_snapshot = next_accounting
            self.outbox = next_outbox
            self.runtime_state["open_orders_generation"] += 1
            self.runtime_state["updated_at"] = now
            return orders

    async def commit_shadow_cancel(
        self,
        *,
        order: ManagedOrder,
        shadow_order: Any,
        now: datetime,
        writer_fence: int,
    ) -> ManagedOrder:
        """Atomically cancel one simulated order and release its reservation."""

        now = require_utc(now, field="now")
        async with self._lock:
            self._require_writer_fence(writer_fence=writer_fence, now=now)
            if (
                order.status is not OrderStatus.CANCELLED
                or order.platform_order_id is None
                or order.reservation_pusd != 0
                or shadow_order.state != "CANCELLED"
                or shadow_order.platform_order_id != order.platform_order_id
                or shadow_order.intent != order.intent
            ):
                raise RuntimeError("SHADOW_CANCEL_INVALID")

            managed_matches = [
                current
                for current in self.managed_orders.values()
                if current.local_order_id == order.local_order_id
                or current.intent.intent_id == order.intent.intent_id
                or current.platform_order_id == order.platform_order_id
            ]
            shadow_matches = [
                current
                for current in self.shadow_orders.values()
                if current.shadow_order_id == shadow_order.shadow_order_id
                or current.platform_order_id == shadow_order.platform_order_id
                or current.intent.intent_id == order.intent.intent_id
            ]
            if len(managed_matches) != 1 or len(shadow_matches) != 1:
                raise RuntimeError("SHADOW_CANCEL_IDEMPOTENCY_CONFLICT")
            current = managed_matches[0]
            current_shadow = shadow_matches[0]
            if (
                current.local_order_id != order.local_order_id
                or current.intent != order.intent
                or current.platform_order_id != order.platform_order_id
                or not self._same_shadow_identity(
                    order=order,
                    shadow_order=shadow_order,
                    existing=current_shadow,
                )
                or current.filled_quantity != order.filled_quantity
                or current_shadow.remaining_quantity != shadow_order.remaining_quantity
            ):
                raise RuntimeError("SHADOW_CANCEL_IDEMPOTENCY_CONFLICT")
            if current.status is OrderStatus.CANCELLED and current_shadow.state == "CANCELLED":
                cancel_events = [
                    item
                    for item in self.outbox
                    if item.get("topic") == "shadow.order.cancelled"
                    and item.get("aggregate_id") == current.local_order_id
                ]
                if (
                    self._shadow_submit_replay_complete(
                        current=current,
                        current_shadow=current_shadow,
                    )
                    and len(cancel_events) == 1
                ):
                    return current
                raise RuntimeError("SHADOW_CANCEL_AGGREGATE_INCOMPLETE")
            if current.status not in {
                OrderStatus.LIVE,
                OrderStatus.PARTIAL,
                OrderStatus.CANCEL_PENDING,
            } or current_shadow.state not in {"LIVE", "PARTIAL"}:
                raise RuntimeError("SHADOW_ORDER_NOT_CANCELLABLE")
            if (
                self.accounting_snapshot is None
                or self.accounting_snapshot.get("cash_pusd") is None
            ):
                raise RuntimeError("ACCOUNTING_EVIDENCE_MISSING")

            next_reservations = dict(self.loss_reservations)
            if order.intent.side is OrderSide.BUY and current.reservation_pusd > 0:
                reservation = next_reservations.get(order.intent.intent_id)
                if reservation != current.reservation_pusd:
                    raise RuntimeError("SHADOW_RESERVATION_MAPPING_CONFLICT")
                next_reservations.pop(order.intent.intent_id)
            next_orders = [
                item for item in self.orders if item.get("local_order_id") != order.local_order_id
            ]
            next_orders.append(self._managed_payload(order))
            next_accounting = dict(self.accounting_snapshot)
            next_accounting.update(
                {
                    "snapshot_id": str(uuid4()),
                    "total_exposure_pusd": sum(
                        (Decimal(str(value)) for value in next_reservations.values()),
                        Decimal("0"),
                    )
                    + self._position_cost(self.positions),
                    "captured_at": self._next_accounting_time(self.accounting_snapshot, now),
                    "evidence_hash": f"shadow-cancel:{order.local_order_id}",
                }
            )
            next_outbox = [
                *self.outbox,
                {
                    "event_id": str(uuid4()),
                    "topic": "shadow.order.cancelled",
                    "aggregate_id": order.local_order_id,
                    "payload": {
                        "platform_order_id": order.platform_order_id,
                        "shadow_order_id": shadow_order.shadow_order_id,
                        "writer_fence": writer_fence,
                    },
                    "created_at": now,
                },
            ]

            self.managed_orders[order.local_order_id] = order
            self.orders = next_orders
            self.shadow_orders[shadow_order.platform_order_id] = shadow_order
            self.loss_reservations = next_reservations
            self.accounting_snapshot = next_accounting
            self.outbox = next_outbox
            self.runtime_state["open_orders_generation"] += 1
            self.runtime_state["updated_at"] = now
            return order

    async def apply_shadow_fill(
        self,
        *,
        order: ManagedOrder,
        fill: Any,
        book: Any,
        now: datetime,
        writer_fence: int,
        sibling_cancellations: tuple[tuple[ManagedOrder, Any], ...] = (),
    ) -> ManagedOrder | None:
        async with self._lock:
            return await self._apply_shadow_fill_locked(
                order=order,
                fill=fill,
                book=book,
                now=now,
                writer_fence=writer_fence,
                sibling_cancellations=sibling_cancellations,
            )

    async def _apply_shadow_fill_locked(
        self,
        *,
        order: ManagedOrder,
        fill: Any,
        book: Any,
        now: datetime,
        writer_fence: int,
        sibling_cancellations: tuple[tuple[ManagedOrder, Any], ...],
    ) -> ManagedOrder | None:
        now = require_utc(now, field="now")
        self._require_writer_fence(writer_fence=writer_fence, now=now)
        if (
            fill.quantity <= 0
            or fill.price != order.intent.price
            or fill.filled_at != book.observed_at
            or book.token_id != order.intent.token_id
        ):
            raise RuntimeError("SHADOW_FILL_INVALID")
        generation_key = (book.token_id, book.generation)
        if generation_key in self.book_generations:
            return None
        current_managed = self.managed_orders.get(order.local_order_id)
        if (
            current_managed != order
            or order.status not in {OrderStatus.LIVE, OrderStatus.PARTIAL}
            or any(existing.fill_id == fill.fill_id for existing in self.shadow_fills)
        ):
            raise RuntimeError("SHADOW_MANAGED_ORDER_MAPPING_CONFLICT")
        shadow_order = self.shadow_orders.get(order.platform_order_id)
        if (
            shadow_order is None
            or shadow_order.state not in {"LIVE", "PARTIAL"}
            or shadow_order.shadow_order_id != fill.shadow_order_id
            or shadow_order.intent != order.intent
        ):
            raise RuntimeError("SHADOW_ORDER_NOT_FILLABLE")
        remaining = shadow_order.remaining_quantity - fill.quantity
        if remaining < 0:
            raise RuntimeError("SHADOW_FILL_EXCEEDS_REMAINING")
        open_statuses = {
            OrderStatus.PENDING,
            OrderStatus.LIVE,
            OrderStatus.PARTIAL,
            OrderStatus.CANCEL_PENDING,
            OrderStatus.UNKNOWN,
        }
        validated_siblings: list[tuple[ManagedOrder, Any, ManagedOrder, Any]] = []
        if order.intent.side is OrderSide.BUY:
            expected_siblings = {
                current.local_order_id: current
                for current in self.managed_orders.values()
                if current.local_order_id != order.local_order_id
                and current.intent.condition_id == order.intent.condition_id
                and current.intent.side is OrderSide.BUY
                and current.status in open_statuses
            }
            provided_ids = {projected.local_order_id for projected, _ in sibling_cancellations}
            if provided_ids != set(expected_siblings) or len(provided_ids) != len(
                sibling_cancellations
            ):
                raise RuntimeError("SHADOW_BUY_SIBLING_SET_INCOMPLETE")
            for projected, projected_shadow in sibling_cancellations:
                sibling = expected_siblings[projected.local_order_id]
                sibling_shadow = self.shadow_orders.get(sibling.platform_order_id)
                if (
                    projected.status is not OrderStatus.CANCELLED
                    or projected.reservation_pusd != 0
                    or projected.intent != sibling.intent
                    or projected.platform_order_id != sibling.platform_order_id
                    or projected.filled_quantity != sibling.filled_quantity
                    or projected_shadow.state != "CANCELLED"
                    or sibling_shadow is None
                    or projected_shadow.shadow_order_id != sibling_shadow.shadow_order_id
                    or projected_shadow.platform_order_id != sibling_shadow.platform_order_id
                    or projected_shadow.intent != sibling_shadow.intent
                    or projected_shadow.remaining_quantity != sibling_shadow.remaining_quantity
                    or sibling_shadow.state not in {"LIVE", "PARTIAL"}
                ):
                    raise RuntimeError("SHADOW_BUY_SIBLING_MAPPING_CONFLICT")
                validated_siblings.append((sibling, sibling_shadow, projected, projected_shadow))
        elif sibling_cancellations:
            raise RuntimeError("SHADOW_SELL_SIBLING_CANCEL_FORBIDDEN")
        key = (order.intent.condition_id, order.intent.token_id)
        current = next(
            (
                item
                for item in self.positions
                if (item.get("condition_id"), item.get("token_id")) == key
            ),
            None,
        )
        prior = Decimal(str(current.get("quantity") or 0)) if current else Decimal("0")
        prior_cost = (
            Decimal(str(current.get("average_cost_pusd") or 0)) if current else Decimal("0")
        )
        quantity = (
            prior + fill.quantity if order.intent.side is OrderSide.BUY else prior - fill.quantity
        )
        if quantity < 0:
            raise RuntimeError("SHADOW_SELL_EXCEEDS_POSITION")
        if self.accounting_snapshot is None or self.accounting_snapshot.get("cash_pusd") is None:
            raise RuntimeError("ACCOUNTING_EVIDENCE_MISSING")

        # Everything above is validation only. Build the complete post-fill projection before
        # mutating any repository state so every rejected SELL/fill has zero observable effects,
        # matching PostgreSQL transaction rollback semantics.
        filled = order.filled_quantity + fill.quantity
        completed = filled >= order.intent.quantity
        reservation = Decimal("0")
        partial_buy_cancelled = order.intent.side is OrderSide.BUY and not completed
        updated = order.model_copy(
            update={
                "filled_quantity": filled,
                "reservation_pusd": reservation,
                "status": (
                    OrderStatus.FILLED
                    if completed
                    else OrderStatus.CANCELLED
                    if partial_buy_cancelled
                    else OrderStatus.PARTIAL
                ),
                "updated_at": now,
                "reason": ("BUY_FILL_LIQUIDITY_RETIRED" if partial_buy_cancelled else order.reason),
            }
        )
        next_reservations = dict(self.loss_reservations)
        if order.intent.side is OrderSide.BUY:
            if next_reservations.get(order.intent.intent_id) != order.reservation_pusd:
                raise RuntimeError("SHADOW_RESERVATION_MAPPING_CONFLICT")
            next_reservations.pop(order.intent.intent_id, None)
            for sibling, _, _, _ in validated_siblings:
                if next_reservations.get(sibling.intent.intent_id) != sibling.reservation_pusd:
                    raise RuntimeError("SHADOW_RESERVATION_MAPPING_CONFLICT")
                next_reservations.pop(sibling.intent.intent_id)
        next_positions = [
            item
            for item in self.positions
            if (item.get("condition_id"), item.get("token_id")) != key
        ]
        next_position_generation = int(self.runtime_state["positions_generation"]) + 1
        average_cost = (
            ((prior * prior_cost) + (fill.quantity * fill.price)) / quantity
            if order.intent.side is OrderSide.BUY and quantity > 0
            else (prior_cost if quantity > 0 else None)
        )
        next_positions.append(
            {
                "condition_id": order.intent.condition_id,
                "token_id": order.intent.token_id,
                "quantity": quantity,
                "average_cost_pusd": average_cost,
                "generation": next_position_generation,
                "observed_at": now,
            }
        )
        cash_change = fill.price * fill.quantity
        cash = Decimal(str(self.accounting_snapshot["cash_pusd"]))
        cash = cash - cash_change if order.intent.side is OrderSide.BUY else cash + cash_change
        realized = (
            (fill.price - prior_cost) * fill.quantity
            if order.intent.side is OrderSide.SELL
            else Decimal("0")
        )
        next_accounting = {
            "snapshot_id": str(uuid4()),
            "cash_pusd": cash,
            "equity_pusd": cash
            + sum(
                (
                    Decimal(str(item["quantity"]))
                    * Decimal(str(item.get("average_cost_pusd") or 0))
                    for item in next_positions
                ),
                Decimal("0"),
            ),
            "total_exposure_pusd": sum(next_reservations.values(), Decimal("0"))
            + self._position_cost(next_positions),
            "intraday_pnl_pusd": Decimal(str(self.accounting_snapshot["intraday_pnl_pusd"]))
            + realized,
            "captured_at": self._next_accounting_time(self.accounting_snapshot, now),
            "evidence_hash": f"shadow-fill:{fill.fill_id}",
        }
        affected_ids = {
            order.local_order_id,
            *(projected.local_order_id for _, _, projected, _ in validated_siblings),
        }
        next_orders = [
            item for item in self.orders if item.get("local_order_id") not in affected_ids
        ]
        next_orders.append(self._managed_payload(updated))
        next_orders.extend(
            self._managed_payload(projected) for _, _, projected, _ in validated_siblings
        )
        next_outbox = [
            *self.outbox,
            {
                "event_id": str(uuid4()),
                "topic": "shadow.fill.applied",
                "aggregate_id": order.local_order_id,
                "payload": {"fill_id": fill.fill_id, "writer_fence": writer_fence},
                "created_at": now,
            },
        ]
        if partial_buy_cancelled:
            next_outbox.append(
                {
                    "event_id": str(uuid4()),
                    "topic": "shadow.order.cancelled",
                    "aggregate_id": order.local_order_id,
                    "payload": {
                        "reason": "BUY_FILL_LIQUIDITY_RETIRED",
                        "writer_fence": writer_fence,
                    },
                    "created_at": now,
                }
            )
        for _, _, projected, projected_shadow in validated_siblings:
            next_outbox.append(
                {
                    "event_id": str(uuid4()),
                    "topic": "shadow.order.cancelled",
                    "aggregate_id": projected.local_order_id,
                    "payload": {
                        "reason": "SIBLING_BUY_FILL_LIQUIDITY_RETIRED",
                        "shadow_order_id": projected_shadow.shadow_order_id,
                        "writer_fence": writer_fence,
                    },
                    "created_at": now,
                }
            )

        self.book_generations.add(generation_key)
        self.runtime_state["positions_generation"] = next_position_generation
        self.runtime_state["open_orders_generation"] += 1
        self.runtime_state["cash_generation"] += 1
        self.loss_reservations = next_reservations
        self.positions = next_positions
        self.accounting_snapshot.update(next_accounting)
        self.managed_orders[updated.local_order_id] = updated
        for _, _, projected, projected_shadow in validated_siblings:
            self.managed_orders[projected.local_order_id] = projected
            self.shadow_orders[projected_shadow.platform_order_id] = projected_shadow
        self.orders = next_orders
        self.outbox = next_outbox
        self.shadow_fills.append(fill)
        self.shadow_orders[order.platform_order_id] = replace(
            shadow_order,
            remaining_quantity=remaining,
            state=(
                "FILLED" if remaining == 0 else "CANCELLED" if partial_buy_cancelled else "PARTIAL"
            ),
            updated_at=fill.filled_at,
        )
        return updated

    async def stop_flat_close_only_strategies(self, *, writer_fence: int, now: datetime) -> int:
        now = require_utc(now, field="now")
        async with self._lock:
            self._require_writer_fence(writer_fence=writer_fence, now=now)
            stopped = 0
            for key, strategy in tuple(self.strategies.items()):
                if strategy.lifecycle is not Lifecycle.CLOSE_ONLY:
                    continue
                has_position = any(
                    item.get("condition_id") == strategy.condition_id
                    and Decimal(str(item.get("quantity") or 0)) > 0
                    for item in self.positions
                )
                has_open_order = any(
                    order.intent.strategy_id == strategy.strategy_id
                    and order.status.value
                    in {"PENDING", "LIVE", "PARTIAL", "CANCEL_PENDING", "UNKNOWN"}
                    for order in self.managed_orders.values()
                )
                if not has_position and not has_open_order:
                    self.strategies[key] = strategy.model_copy(
                        update={"lifecycle": Lifecycle.STOPPED, "stopped_at": now}
                    )
                    stopped += 1
            return stopped

    async def initialize_shadow_accounting(
        self, *, initial_cash_pusd: object, now: datetime, writer_fence: int
    ) -> None:
        now = require_utc(now, field="now")
        async with self._lock:
            self._require_writer_fence(writer_fence=writer_fence, now=now)
            if self.accounting_snapshot is not None:
                return
            self.accounting_snapshot = {
                "snapshot_id": str(uuid4()),
                "cash_pusd": initial_cash_pusd,
                "equity_pusd": initial_cash_pusd,
                "intraday_pnl_pusd": 0,
                "total_exposure_pusd": 0,
                "pnl_known": True,
                "captured_at": now,
                "evidence_hash": "shadow-opening-boundary",
            }
            self.runtime_state["pnl_known"] = True

    async def reserve(self, intent_id: str, amount: object) -> bool:
        if intent_id in self.loss_reservations:
            return False
        summary = await self.accounting_summary()
        snapshot = summary["snapshot"] or {}
        available = snapshot.get("cash_pusd", 0) - sum(self.loss_reservations.values())
        if available < amount:
            return False
        self.loss_reservations[intent_id] = amount
        return True

    async def release(self, intent_id: str) -> None:
        self.loss_reservations.pop(intent_id, None)

    async def list_managed_orders(self) -> tuple[ManagedOrder, ...]:
        return tuple(self.managed_orders.values())

    async def put_managed_order(self, order: ManagedOrder) -> None:
        self.managed_orders[order.local_order_id] = order
        payload = self._managed_payload(order)
        self.orders = [
            item for item in self.orders if item.get("local_order_id") != order.local_order_id
        ]
        self.orders.append(payload)

    async def set_account_unknown(self, *, reason: str, now: datetime, writer_fence: int) -> None:
        now = require_utc(now, field="now")
        async with self._lock:
            # Account degradation is itself a runtime-state write. Fence it exactly like
            # submit/cancel/fill so a stale worker cannot poison a replacement writer's state.
            self._require_writer_fence(writer_fence=writer_fence, now=now)
            self.runtime_state.update(
                {
                    "account_state": "UNKNOWN",
                    "last_error": reason[:500],
                    "updated_at": now,
                }
            )
