from __future__ import annotations

import asyncio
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
from agent_poly.domain.enums import IntentStatus, JobStatus, Lifecycle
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

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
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
        self.loss_reservations: dict[str, Any] = {}
        self.accounting_snapshot: dict[str, Any] | None = None
        self.book_generations: set[tuple[str, str]] = set()

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        return None

    async def seed_snapshot(self, snapshot: FrozenCandidateSnapshot) -> None:
        async with self._lock:
            self.snapshot = snapshot
            self.markets = {item.condition_id: item for item in snapshot.candidates}

    async def replace_markets(self, *, snapshot: FrozenCandidateSnapshot) -> None:
        await self.seed_snapshot(snapshot)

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
            fence = 1 if current is None else current[1] + (current[0] != holder_id)
            self.writer_leases[lease_name] = (
                holder_id,
                fence,
                now + timedelta(seconds=lease_seconds),
            )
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
        current = self.writer_leases.get("runtime-writer")
        if current is None or current[:2] != (holder_id, fence_token) or current[2] < now:
            return False
        self.runtime_heartbeat = {
            "holder_id": holder_id,
            "fence_token": fence_token,
            "heartbeat_at": require_utc(now, field="now"),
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

    async def apply_shadow_fill(
        self,
        *,
        order: ManagedOrder,
        fill: Any,
        book: Any,
        now: datetime,
        writer_fence: int,
    ) -> ManagedOrder | None:
        from agent_poly.domain.enums import OrderSide, OrderStatus  # noqa: PLC0415

        lease = self.writer_leases.get("runtime-writer")
        if (
            int(self.runtime_state["writer_fence"]) != writer_fence
            or lease is None
            or lease[1] != writer_fence
            or lease[2] < now
        ):
            raise RuntimeError("RUNTIME_WRITER_FENCE_LOST")
        generation_key = (book.token_id, book.generation)
        if generation_key in self.book_generations:
            return None
        self.book_generations.add(generation_key)
        filled = order.filled_quantity + fill.quantity
        completed = filled >= order.intent.quantity
        reservation = Decimal("0") if completed else order.reservation_pusd
        updated = order.model_copy(
            update={
                "filled_quantity": filled,
                "reservation_pusd": reservation,
                "status": OrderStatus.FILLED if completed else OrderStatus.PARTIAL,
                "updated_at": require_utc(now, field="now"),
            }
        )
        if order.intent.side is OrderSide.BUY:
            if completed:
                await self.release(order.intent.intent_id)
            else:
                self.loss_reservations[order.intent.intent_id] = order.intent.price * (
                    order.intent.quantity - filled
                )
                reservation = self.loss_reservations[order.intent.intent_id]
                updated = updated.model_copy(update={"reservation_pusd": reservation})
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
        self.runtime_state["positions_generation"] += 1
        self.runtime_state["open_orders_generation"] += 1
        self.runtime_state["cash_generation"] += 1
        self.positions = [
            item
            for item in self.positions
            if (item.get("condition_id"), item.get("token_id")) != key
        ]
        average_cost = (
            ((prior * prior_cost) + (fill.quantity * fill.price)) / quantity
            if order.intent.side is OrderSide.BUY and quantity > 0
            else (prior_cost if quantity > 0 else None)
        )
        self.positions.append(
            {
                "condition_id": order.intent.condition_id,
                "token_id": order.intent.token_id,
                "quantity": quantity,
                "average_cost_pusd": average_cost,
                "generation": self.runtime_state["positions_generation"],
                "observed_at": now,
            }
        )
        if self.accounting_snapshot is not None:
            cash_change = fill.price * fill.quantity
            cash = Decimal(str(self.accounting_snapshot["cash_pusd"]))
            cash = cash - cash_change if order.intent.side is OrderSide.BUY else cash + cash_change
            exposure = sum(self.loss_reservations.values(), Decimal("0"))
            realized = (
                (fill.price - prior_cost) * fill.quantity
                if order.intent.side is OrderSide.SELL
                else Decimal("0")
            )
            self.accounting_snapshot.update(
                {
                    "cash_pusd": cash,
                    "equity_pusd": cash
                    + sum(
                        (
                            Decimal(str(item["quantity"]))
                            * Decimal(str(item.get("average_cost_pusd") or 0))
                            for item in self.positions
                        ),
                        Decimal("0"),
                    ),
                    "total_exposure_pusd": exposure,
                    "intraday_pnl_pusd": Decimal(str(self.accounting_snapshot["intraday_pnl_pusd"]))
                    + realized,
                    "captured_at": now,
                }
            )
        shadow_order = self.shadow_orders.get(order.platform_order_id)
        if shadow_order is None:
            raise RuntimeError("SHADOW_ORDER_NOT_FOUND")
        remaining = shadow_order.remaining_quantity - fill.quantity
        if remaining < 0:
            raise RuntimeError("SHADOW_FILL_EXCEEDS_REMAINING")
        self.shadow_fills.append(fill)
        self.shadow_orders[order.platform_order_id] = replace(
            shadow_order,
            remaining_quantity=remaining,
            state="FILLED" if remaining == 0 else "PARTIAL",
            updated_at=fill.filled_at,
        )
        await self.put_managed_order(updated)
        return updated

    async def stop_flat_close_only_strategies(self, *, writer_fence: int, now: datetime) -> int:
        lease = self.writer_leases.get("runtime-writer")
        if (
            int(self.runtime_state["writer_fence"]) != writer_fence
            or lease is None
            or lease[1] != writer_fence
            or lease[2] < now
        ):
            raise RuntimeError("RUNTIME_WRITER_FENCE_LOST")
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
        self, *, initial_cash_pusd: object, now: datetime
    ) -> None:
        if self.accounting_snapshot is not None:
            return
        self.accounting_snapshot = {
            "snapshot_id": str(uuid4()),
            "cash_pusd": initial_cash_pusd,
            "equity_pusd": initial_cash_pusd,
            "intraday_pnl_pusd": 0,
            "total_exposure_pusd": 0,
            "pnl_known": True,
            "captured_at": require_utc(now, field="now"),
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
        self.orders = [
            item for item in self.orders if item.get("local_order_id") != order.local_order_id
        ]
        self.orders.append(payload)

    async def set_account_unknown(self, *, reason: str, now: datetime) -> None:
        self.runtime_state.update(
            {
                "account_state": "UNKNOWN",
                "last_error": reason,
                "updated_at": require_utc(now, field="now"),
            }
        )
