from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from agent_poly.domain.enums import OrderSide, OrderStatus
from agent_poly.domain.models import AccountRiskState, ManagedOrder, OrderIntent
from agent_poly.domain.risk import RiskEngine
from agent_poly.domain.types import require_utc


@dataclass(frozen=True, slots=True)
class SubmitResult:
    accepted: bool
    platform_order_id: str | None = None
    rejection_reason: str | None = None


@dataclass(frozen=True, slots=True)
class CancelResult:
    confirmed: bool
    reason: str | None = None


class ExecutionPort(Protocol):
    async def submit(self, intent: OrderIntent) -> SubmitResult: ...

    async def cancel(self, platform_order_id: str) -> CancelResult: ...


class LossBudgetPort(Protocol):
    async def reserve(self, intent_id: str, amount: object) -> bool: ...

    async def release(self, intent_id: str) -> None: ...


class OrderManager:
    def __init__(self, execution: ExecutionPort, budget: LossBudgetPort, risk: RiskEngine) -> None:
        self._execution = execution
        self._budget = budget
        self._risk = risk

    async def submit(
        self,
        *,
        local_order_id: str,
        intent: OrderIntent,
        latest_risk: AccountRiskState,
        now: datetime,
    ) -> ManagedOrder:
        now = require_utc(now, field="now")
        decision = self._risk.evaluate(intent, latest_risk)
        if not decision.allowed:
            return ManagedOrder(
                local_order_id=local_order_id,
                intent=intent,
                status=OrderStatus.REJECTED,
                updated_at=now,
                reason="|".join(decision.reasons),
            )

        reserved = False
        if intent.side is OrderSide.BUY:
            reserved = await self._budget.reserve(intent.intent_id, intent.max_loss_pusd)
            if not reserved:
                return ManagedOrder(
                    local_order_id=local_order_id,
                    intent=intent,
                    status=OrderStatus.REJECTED,
                    updated_at=now,
                    reason="LOSS_BUDGET_RESERVATION_DENIED",
                )

        try:
            result = await self._execution.submit(intent)
        except Exception:
            # The network boundary is ambiguous. Reservation is intentionally retained.
            return ManagedOrder(
                local_order_id=local_order_id,
                intent=intent,
                status=OrderStatus.UNKNOWN,
                reservation_pusd=intent.max_loss_pusd if reserved else 0,
                updated_at=now,
                reason="SUBMIT_OUTCOME_UNKNOWN",
            )

        if not result.accepted:
            if reserved:
                await self._budget.release(intent.intent_id)
            return ManagedOrder(
                local_order_id=local_order_id,
                intent=intent,
                status=OrderStatus.REJECTED,
                reservation_pusd=Decimal("0"),
                updated_at=now,
                reason=result.rejection_reason or "PLATFORM_REJECTED",
            )
        if not result.platform_order_id:
            return ManagedOrder(
                local_order_id=local_order_id,
                intent=intent,
                status=OrderStatus.UNKNOWN,
                reservation_pusd=intent.max_loss_pusd if reserved else 0,
                updated_at=now,
                reason="PLATFORM_ORDER_ID_MISSING",
            )
        return ManagedOrder(
            local_order_id=local_order_id,
            intent=intent,
            status=OrderStatus.LIVE,
            platform_order_id=result.platform_order_id,
            reservation_pusd=intent.max_loss_pusd if reserved else 0,
            updated_at=now,
        )

    async def cancel(self, order: ManagedOrder, *, now: datetime) -> ManagedOrder:
        now = require_utc(now, field="now")
        if order.status not in {OrderStatus.LIVE, OrderStatus.PARTIAL, OrderStatus.CANCEL_PENDING}:
            return order
        if not order.platform_order_id:
            return order.model_copy(
                update={
                    "status": OrderStatus.UNKNOWN,
                    "updated_at": now,
                    "reason": "CANCEL_WITHOUT_PLATFORM_ID",
                }
            )
        try:
            result = await self._execution.cancel(order.platform_order_id)
        except Exception:
            result = CancelResult(confirmed=False, reason="CANCEL_OUTCOME_UNKNOWN")
        if not result.confirmed:
            return order.model_copy(
                update={
                    "status": OrderStatus.UNKNOWN,
                    "updated_at": now,
                    "reason": result.reason or "CANCEL_UNCONFIRMED",
                }
            )
        if order.reservation_pusd > 0:
            await self._budget.release(order.intent.intent_id)
        return order.model_copy(
            update={
                "status": OrderStatus.CANCELLED,
                "reservation_pusd": Decimal("0"),
                "updated_at": now,
                "reason": None,
            }
        )

    @staticmethod
    def replacement_allowed(order: ManagedOrder) -> bool:
        return order.status in {OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.FILLED}
