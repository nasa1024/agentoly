from datetime import datetime
from decimal import Decimal

import pytest

from agent_poly.domain.enums import OrderStatus
from agent_poly.domain.orders import CancelResult, OrderManager, SubmitResult
from agent_poly.domain.risk import RiskEngine
from tests.conftest import make_intent, make_risk


class Budget:
    def __init__(self, *, allow: bool = True) -> None:
        self.allow = allow
        self.reserved: dict[str, object] = {}
        self.released: list[str] = []

    async def reserve(self, intent_id: str, amount: object) -> bool:
        if self.allow:
            self.reserved[intent_id] = amount
        return self.allow

    async def release(self, intent_id: str) -> None:
        self.released.append(intent_id)
        self.reserved.pop(intent_id, None)


class Execution:
    def __init__(
        self,
        submit: SubmitResult | Exception,
        cancel: CancelResult | Exception | None = None,
    ) -> None:
        self.submit_result = submit
        self.cancel_result = cancel or CancelResult(confirmed=True)

    async def submit(self, intent: object) -> SubmitResult:
        if isinstance(self.submit_result, Exception):
            raise self.submit_result
        return self.submit_result

    async def cancel(self, platform_order_id: str) -> CancelResult:
        if isinstance(self.cancel_result, Exception):
            raise self.cancel_result
        return self.cancel_result


@pytest.mark.asyncio
async def test_missing_platform_id_becomes_unknown_and_retains_budget(fixed_now: datetime) -> None:
    budget = Budget()
    manager = OrderManager(Execution(SubmitResult(accepted=True)), budget, RiskEngine())
    order = await manager.submit(
        local_order_id="local-1",
        intent=make_intent(fixed_now),
        latest_risk=make_risk(),
        now=fixed_now,
    )
    assert order.status is OrderStatus.UNKNOWN
    assert order.reason == "PLATFORM_ORDER_ID_MISSING"
    assert order.reservation_pusd == Decimal("5")
    assert budget.released == []
    assert not manager.replacement_allowed(order)


@pytest.mark.asyncio
async def test_ambiguous_submit_retains_budget_and_freezes_replacement(fixed_now: datetime) -> None:
    budget = Budget()
    manager = OrderManager(Execution(TimeoutError()), budget, RiskEngine())
    order = await manager.submit(
        local_order_id="local-1",
        intent=make_intent(fixed_now),
        latest_risk=make_risk(),
        now=fixed_now,
    )
    assert order.status is OrderStatus.UNKNOWN
    assert budget.reserved == {"intent-1": Decimal("5")}
    assert not manager.replacement_allowed(order)


@pytest.mark.asyncio
async def test_authoritative_rejection_releases_budget(fixed_now: datetime) -> None:
    budget = Budget()
    manager = OrderManager(
        Execution(SubmitResult(accepted=False, rejection_reason="NO")), budget, RiskEngine()
    )
    order = await manager.submit(
        local_order_id="local-1",
        intent=make_intent(fixed_now),
        latest_risk=make_risk(),
        now=fixed_now,
    )
    assert order.status is OrderStatus.REJECTED
    assert budget.released == ["intent-1"]
    assert manager.replacement_allowed(order)


@pytest.mark.asyncio
async def test_unconfirmed_cancel_retains_reservation(fixed_now: datetime) -> None:
    budget = Budget()
    manager = OrderManager(
        Execution(
            SubmitResult(accepted=True, platform_order_id="platform-1"),
            CancelResult(confirmed=False, reason="CANCEL_UNCONFIRMED"),
        ),
        budget,
        RiskEngine(),
    )
    live = await manager.submit(
        local_order_id="local-1",
        intent=make_intent(fixed_now),
        latest_risk=make_risk(),
        now=fixed_now,
    )
    cancelled = await manager.cancel(live, now=fixed_now)
    assert cancelled.status is OrderStatus.UNKNOWN
    assert cancelled.reservation_pusd == Decimal("5")
    assert budget.released == []
    assert not manager.replacement_allowed(cancelled)


@pytest.mark.asyncio
async def test_confirmed_cancel_releases_reservation(fixed_now: datetime) -> None:
    budget = Budget()
    manager = OrderManager(
        Execution(SubmitResult(accepted=True, platform_order_id="platform-1")),
        budget,
        RiskEngine(),
    )
    live = await manager.submit(
        local_order_id="local-1",
        intent=make_intent(fixed_now),
        latest_risk=make_risk(),
        now=fixed_now,
    )
    cancelled = await manager.cancel(live, now=fixed_now)
    assert cancelled.status is OrderStatus.CANCELLED
    assert cancelled.reservation_pusd == 0
    assert budget.released == ["intent-1"]
