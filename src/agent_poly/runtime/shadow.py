from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from uuid import uuid4

from agent_poly.domain.enums import OrderSide
from agent_poly.domain.models import OrderIntent
from agent_poly.domain.orders import CancelResult, SubmitResult
from agent_poly.domain.types import require_utc


@dataclass(frozen=True, slots=True)
class ShadowOrder:
    shadow_order_id: str
    platform_order_id: str
    intent: OrderIntent
    remaining_quantity: Decimal
    state: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ShadowFill:
    fill_id: str
    shadow_order_id: str
    quantity: Decimal
    price: Decimal
    filled_at: datetime


class ShadowStore(Protocol):
    async def put_shadow_order(self, order: ShadowOrder) -> None: ...

    async def get_shadow_order_by_platform_id(
        self, platform_order_id: str
    ) -> ShadowOrder | None: ...

    async def put_shadow_fill(self, fill: ShadowFill) -> None: ...


class ShadowExecutionPort:
    """Local simulator with no authenticated client and no heartbeat surface."""

    __slots__ = ("_store", "_clock")

    def __init__(self, *, store: ShadowStore, clock: object | None = None) -> None:
        self._store = store
        self._clock = clock

    async def submit(self, intent: OrderIntent) -> SubmitResult:
        now = require_utc(intent.created_at, field="created_at")
        platform_order_id = f"shadow-{uuid4()}"
        order = ShadowOrder(
            shadow_order_id=str(uuid4()),
            platform_order_id=platform_order_id,
            intent=intent,
            remaining_quantity=intent.quantity,
            state="LIVE",
            created_at=now,
            updated_at=now,
        )
        await self._store.put_shadow_order(order)
        return SubmitResult(accepted=True, platform_order_id=platform_order_id)

    async def cancel(self, platform_order_id: str) -> CancelResult:
        order = await self._store.get_shadow_order_by_platform_id(platform_order_id)
        if order is None:
            return CancelResult(confirmed=False, reason="SHADOW_ORDER_NOT_FOUND")
        if order.state in {"FILLED", "CANCELLED"}:
            return CancelResult(confirmed=order.state == "CANCELLED", reason=order.state)
        await self._store.put_shadow_order(replace(order, state="CANCELLED"))
        return CancelResult(confirmed=True)

    async def simulate_cross(
        self,
        *,
        platform_order_id: str,
        observed_price: Decimal,
        available_quantity: Decimal,
        observed_at: datetime,
        persist: bool = True,
    ) -> ShadowFill | None:
        observed_at = require_utc(observed_at, field="observed_at")
        order = await self._store.get_shadow_order_by_platform_id(platform_order_id)
        if order is None or order.state not in {"LIVE", "PARTIAL"}:
            return None
        crosses = (
            observed_price <= order.intent.price
            if order.intent.side is OrderSide.BUY
            else observed_price >= order.intent.price
        )
        if not crosses or available_quantity <= 0:
            return None
        quantity = min(order.remaining_quantity, available_quantity)
        remaining = order.remaining_quantity - quantity
        fill = ShadowFill(
            fill_id=str(uuid4()),
            shadow_order_id=order.shadow_order_id,
            quantity=quantity,
            price=order.intent.price,
            filled_at=observed_at,
        )
        if persist:
            await self._store.put_shadow_fill(fill)
            await self._store.put_shadow_order(
                replace(
                    order,
                    remaining_quantity=remaining,
                    state="FILLED" if remaining == 0 else "PARTIAL",
                    updated_at=observed_at,
                )
            )
        return fill


class LiveCapabilityTripwire:
    """A test double proving that a SHADOW composition cannot call real write methods."""

    def __getattr__(self, name: str) -> object:
        if name in {"submit", "cancel", "heartbeat", "place_order", "cancel_order"}:
            raise AssertionError(f"LIVE_CAPABILITY_REACHED_IN_SHADOW:{name}")
        raise AttributeError(name)
