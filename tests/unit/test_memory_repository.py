from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from agent_poly.adapters.polymarket_public import PublicBookSnapshot
from agent_poly.domain.enums import Lifecycle, OrderSide, OrderStatus
from agent_poly.domain.models import ManagedOrder, SnapshotGenerations, StrategyState
from agent_poly.persistence.memory import InMemoryRepository
from agent_poly.runtime.shadow import ShadowExecutionPort, ShadowOrder
from tests.conftest import make_intent, make_snapshot


async def _armed_repository(
    fixed_now: datetime, *, cash: Decimal = Decimal("200")
) -> tuple[InMemoryRepository, int]:
    repository = InMemoryRepository()
    fence = await repository.acquire_writer_lease(
        lease_name="runtime-writer",
        holder_id="atomic-memory-test",
        now=fixed_now,
        lease_seconds=30,
    )
    assert fence is not None
    assert await repository.heartbeat_runtime(
        holder_id="atomic-memory-test",
        fence_token=fence,
        now=fixed_now,
        last_error=None,
    )
    await repository.initialize_shadow_accounting(
        initial_cash_pusd=cash,
        now=fixed_now,
        writer_fence=fence,
    )
    repository.strategies["strategy-1"] = StrategyState(
        strategy_id="strategy-1",
        condition_id="condition-a",
        lifecycle=Lifecycle.RUNNING,
        allocated_capital_pusd=Decimal("50"),
        expected_daily_pusd=Decimal("5"),
    )
    return repository, fence


def _shadow_submission(
    fixed_now: datetime,
    *,
    suffix: str,
    token_id: str | None = None,
    generations: SnapshotGenerations | None = None,
    side: OrderSide = OrderSide.BUY,
) -> tuple[ManagedOrder, ShadowOrder]:
    intent = make_intent(
        fixed_now,
        intent_id=f"intent-{suffix}",
        strategy_id="strategy-1",
        condition_id="condition-a",
        token_id=token_id or "condition-a-yes",
        side=side,
        generations=generations or SnapshotGenerations(positions=0, open_orders=0, cash=0),
    )
    platform_order_id = f"shadow-platform-{suffix}"
    managed = ManagedOrder(
        local_order_id=f"local-{suffix}",
        intent=intent,
        status=OrderStatus.LIVE,
        platform_order_id=platform_order_id,
        reservation_pusd=(intent.max_loss_pusd if side is OrderSide.BUY else Decimal("0")),
        updated_at=fixed_now,
    )
    shadow = ShadowOrder(
        shadow_order_id=f"shadow-order-{suffix}",
        platform_order_id=platform_order_id,
        intent=intent,
        remaining_quantity=intent.quantity,
        state="LIVE",
        created_at=fixed_now,
        updated_at=fixed_now,
    )
    return managed, shadow


def _atomic_state(repository: InMemoryRepository) -> dict:
    return deepcopy(
        {
            "runtime_state": repository.runtime_state,
            "managed_orders": repository.managed_orders,
            "orders": repository.orders,
            "positions": repository.positions,
            "shadow_orders": repository.shadow_orders,
            "shadow_fills": repository.shadow_fills,
            "book_generations": repository.book_generations,
            "loss_reservations": repository.loss_reservations,
            "accounting_snapshot": repository.accounting_snapshot,
            "outbox": repository.outbox,
        }
    )


@pytest.mark.asyncio
async def test_shadow_buy_pair_commit_is_atomic_idempotent_and_one_generation(
    fixed_now: datetime,
) -> None:
    repository, fence = await _armed_repository(fixed_now)
    repository.positions = [
        {
            "condition_id": "legacy-condition",
            "token_id": "legacy-token",
            "quantity": Decimal("8"),
            "average_cost_pusd": Decimal("0.50"),
            "generation": 0,
            "observed_at": fixed_now,
        }
    ]
    yes = _shadow_submission(fixed_now, suffix="yes", token_id="condition-a-yes")
    no = _shadow_submission(fixed_now, suffix="no", token_id="condition-a-no")

    committed = await repository.commit_shadow_submit_pair(
        orders=(yes[0], no[0]),
        shadow_orders=(yes[1], no[1]),
        now=fixed_now,
        writer_fence=fence,
    )

    assert committed == (yes[0], no[0])
    assert repository.runtime_state["open_orders_generation"] == 1
    assert repository.runtime_state["cash_generation"] == 0
    assert repository.loss_reservations == {
        "intent-yes": Decimal("5"),
        "intent-no": Decimal("5"),
    }
    assert repository.accounting_snapshot is not None
    assert repository.accounting_snapshot["total_exposure_pusd"] == Decimal("14")
    assert [item["topic"] for item in repository.outbox].count("shadow.order.submitted") == 2
    assert [item["topic"] for item in repository.outbox].count("shadow.order_pair.submitted") == 1

    after_first_commit = _atomic_state(repository)
    assert await repository.commit_shadow_submit_pair(
        orders=(yes[0], no[0]),
        shadow_orders=(yes[1], no[1]),
        now=fixed_now,
        writer_fence=fence,
    ) == (yes[0], no[0])
    assert _atomic_state(repository) == after_first_commit

    repository.outbox = [
        item for item in repository.outbox if item["topic"] != "shadow.order_pair.submitted"
    ]
    corrupt_state = _atomic_state(repository)
    with pytest.raises(RuntimeError, match="SHADOW_SUBMIT_PAIR_IDEMPOTENCY_CONFLICT"):
        await repository.commit_shadow_submit_pair(
            orders=(yes[0], no[0]),
            shadow_orders=(yes[1], no[1]),
            now=fixed_now,
            writer_fence=fence,
        )
    assert _atomic_state(repository) == corrupt_state


@pytest.mark.asyncio
async def test_shadow_pair_budget_denial_and_stale_single_submit_have_zero_writes(
    fixed_now: datetime,
) -> None:
    repository, fence = await _armed_repository(fixed_now, cash=Decimal("9"))
    yes = _shadow_submission(fixed_now, suffix="yes", token_id="condition-a-yes")
    no = _shadow_submission(fixed_now, suffix="no", token_id="condition-a-no")
    before = _atomic_state(repository)

    with pytest.raises(RuntimeError, match="LOSS_BUDGET_RESERVATION_DENIED"):
        await repository.commit_shadow_submit_pair(
            orders=(yes[0], no[0]),
            shadow_orders=(yes[1], no[1]),
            now=fixed_now,
            writer_fence=fence,
        )
    assert _atomic_state(repository) == before

    repository.accounting_snapshot["cash_pusd"] = Decimal("200")
    repository.runtime_state["open_orders_generation"] = 1
    stale, stale_shadow = _shadow_submission(
        fixed_now,
        suffix="stale",
        side=OrderSide.SELL,
    )
    before_stale = _atomic_state(repository)
    with pytest.raises(RuntimeError, match="SNAPSHOT_GENERATION_STALE"):
        await repository.commit_shadow_submit(
            order=stale,
            shadow_order=stale_shadow,
            now=fixed_now,
            writer_fence=fence,
        )
    assert _atomic_state(repository) == before_stale


@pytest.mark.asyncio
async def test_standalone_shadow_buy_requires_atomic_pair(fixed_now: datetime) -> None:
    repository, fence = await _armed_repository(fixed_now)
    managed, shadow = _shadow_submission(fixed_now, suffix="gated")
    before = _atomic_state(repository)

    with pytest.raises(RuntimeError, match="SHADOW_BUY_PAIR_REQUIRED"):
        await repository.commit_shadow_submit(
            order=managed,
            shadow_order=shadow,
            now=fixed_now,
            writer_fence=fence,
        )
    assert _atomic_state(repository) == before


@pytest.mark.asyncio
async def test_shadow_buy_pair_commit_rechecks_mutable_control_gates(
    fixed_now: datetime,
) -> None:
    repository, fence = await _armed_repository(fixed_now)
    yes = _shadow_submission(fixed_now, suffix="gated-yes", token_id="condition-a-yes")
    no = _shadow_submission(fixed_now, suffix="gated-no", token_id="condition-a-no")

    kill_state = await repository.set_kill_switch(
        engaged=True,
        expected_revision=0,
        reason="test",
        actor="test",
        now=fixed_now,
    )
    assert kill_state is not None
    before = _atomic_state(repository)
    with pytest.raises(RuntimeError, match="SHADOW_SUBMIT_KILL_SWITCH_ENGAGED"):
        await repository.commit_shadow_submit_pair(
            orders=(yes[0], no[0]),
            shadow_orders=(yes[1], no[1]),
            now=fixed_now,
            writer_fence=fence,
        )
    assert _atomic_state(repository) == before

    cleared = await repository.set_kill_switch(
        engaged=False,
        expected_revision=kill_state.revision,
        reason="test-clear",
        actor="test",
        now=fixed_now,
    )
    assert cleared is not None
    repository.runtime_state["account_state"] = "UNKNOWN"
    before = _atomic_state(repository)
    with pytest.raises(RuntimeError, match="SHADOW_SUBMIT_ACCOUNT_NOT_HEALTHY"):
        await repository.commit_shadow_submit_pair(
            orders=(yes[0], no[0]),
            shadow_orders=(yes[1], no[1]),
            now=fixed_now,
            writer_fence=fence,
        )
    assert _atomic_state(repository) == before

    repository.runtime_state["account_state"] = "HEALTHY"
    repository.strategies["strategy-1"] = repository.strategies["strategy-1"].model_copy(
        update={"lifecycle": Lifecycle.PAUSED}
    )
    before = _atomic_state(repository)
    with pytest.raises(RuntimeError, match="SHADOW_SUBMIT_STRATEGY_NOT_RUNNING"):
        await repository.commit_shadow_submit_pair(
            orders=(yes[0], no[0]),
            shadow_orders=(yes[1], no[1]),
            now=fixed_now,
            writer_fence=fence,
        )
    assert _atomic_state(repository) == before


@pytest.mark.asyncio
async def test_shadow_cancel_atomically_releases_only_reservation_not_position_exposure(
    fixed_now: datetime,
) -> None:
    repository, fence = await _armed_repository(fixed_now)
    repository.positions = [
        {
            "condition_id": "condition-a",
            "token_id": "condition-a-no",
            "quantity": Decimal("8"),
            "average_cost_pusd": Decimal("0.50"),
            "generation": 0,
            "observed_at": fixed_now,
        }
    ]
    yes = _shadow_submission(fixed_now, suffix="cancel-yes", token_id="condition-a-yes")
    no = _shadow_submission(fixed_now, suffix="cancel-no", token_id="condition-a-no")
    await repository.commit_shadow_submit_pair(
        orders=(yes[0], no[0]),
        shadow_orders=(yes[1], no[1]),
        now=fixed_now,
        writer_fence=fence,
    )
    assert repository.accounting_snapshot["total_exposure_pusd"] == Decimal("14")

    cancelled_at = fixed_now + timedelta(seconds=1)
    cancelled = yes[0].model_copy(
        update={
            "status": OrderStatus.CANCELLED,
            "reservation_pusd": Decimal("0"),
            "updated_at": cancelled_at,
        }
    )
    cancelled_shadow = replace(yes[1], state="CANCELLED", updated_at=cancelled_at)
    assert (
        await repository.commit_shadow_cancel(
            order=cancelled,
            shadow_order=cancelled_shadow,
            now=cancelled_at,
            writer_fence=fence,
        )
        == cancelled
    )
    assert repository.loss_reservations == {no[0].intent.intent_id: Decimal("5")}
    assert repository.accounting_snapshot["total_exposure_pusd"] == Decimal("9")
    assert repository.runtime_state["open_orders_generation"] == 2
    assert repository.runtime_state["cash_generation"] == 0

    after_cancel = _atomic_state(repository)
    assert (
        await repository.commit_shadow_cancel(
            order=cancelled,
            shadow_order=cancelled_shadow,
            now=cancelled_at,
            writer_fence=fence,
        )
        == cancelled
    )
    assert _atomic_state(repository) == after_cancel


@pytest.mark.asyncio
async def test_shadow_buy_fill_atomically_cancels_residual_and_sibling(
    fixed_now: datetime,
) -> None:
    repository, fence = await _armed_repository(fixed_now)
    yes = _shadow_submission(fixed_now, suffix="fill-yes", token_id="condition-a-yes")
    no = _shadow_submission(fixed_now, suffix="fill-no", token_id="condition-a-no")
    await repository.commit_shadow_submit_pair(
        orders=(yes[0], no[0]),
        shadow_orders=(yes[1], no[1]),
        now=fixed_now,
        writer_fence=fence,
    )
    observed_at = fixed_now + timedelta(seconds=1)
    book = PublicBookSnapshot(
        token_id=yes[0].intent.token_id,
        generation="position-exposure",
        observed_at=observed_at,
        best_bid=Decimal("0.49"),
        best_ask=Decimal("0.50"),
        bid_quantity=Decimal("4"),
        ask_quantity=Decimal("4"),
    )
    fill = await ShadowExecutionPort(store=repository).simulate_cross(
        platform_order_id=yes[0].platform_order_id,
        observed_price=book.best_ask,
        available_quantity=book.ask_quantity,
        observed_at=observed_at,
        persist=False,
    )
    assert fill is not None
    before_missing_sibling = _atomic_state(repository)
    with pytest.raises(RuntimeError, match="SHADOW_BUY_SIBLING_SET_INCOMPLETE"):
        await repository.apply_shadow_fill(
            order=yes[0],
            fill=fill,
            book=book,
            now=observed_at,
            writer_fence=fence,
        )
    assert _atomic_state(repository) == before_missing_sibling

    cancelled_no = no[0].model_copy(
        update={
            "status": OrderStatus.CANCELLED,
            "reservation_pusd": Decimal("0"),
            "updated_at": observed_at,
            "reason": "SIBLING_BUY_FILL_LIQUIDITY_RETIRED",
        }
    )
    cancelled_no_shadow = replace(no[1], state="CANCELLED", updated_at=observed_at)
    partial = await repository.apply_shadow_fill(
        order=yes[0],
        fill=fill,
        book=book,
        now=observed_at,
        writer_fence=fence,
        sibling_cancellations=((cancelled_no, cancelled_no_shadow),),
    )
    assert partial is not None and partial.status is OrderStatus.CANCELLED
    assert partial.filled_quantity == Decimal("4")
    assert repository.accounting_snapshot["total_exposure_pusd"] == Decimal("2")
    assert repository.loss_reservations == {}
    assert repository.positions[0]["quantity"] == Decimal("4")
    assert repository.managed_orders[no[0].local_order_id] == cancelled_no
    assert repository.shadow_orders[yes[0].platform_order_id].state == "CANCELLED"
    assert repository.shadow_orders[no[0].platform_order_id].state == "CANCELLED"
    assert [item["topic"] for item in repository.outbox].count("shadow.order.cancelled") == 2


@pytest.mark.asyncio
async def test_writer_lease_fences_second_writer(fixed_now: datetime) -> None:
    repository = InMemoryRepository()
    first = await repository.acquire_writer_lease(
        lease_name="runtime-writer", holder_id="one", now=fixed_now, lease_seconds=30
    )
    assert repository.runtime_state["writer_fence"] == 1
    assert repository.runtime_state["heartbeat_at"] is None
    second = await repository.acquire_writer_lease(
        lease_name="runtime-writer", holder_id="two", now=fixed_now, lease_seconds=30
    )
    takeover = await repository.acquire_writer_lease(
        lease_name="runtime-writer",
        holder_id="two",
        now=fixed_now + timedelta(seconds=31),
        lease_seconds=30,
    )
    assert first == 1
    assert second is None
    assert takeover == 2
    assert not await repository.renew_writer_lease(
        lease_name="runtime-writer",
        holder_id="one",
        fence_token=1,
        now=fixed_now + timedelta(seconds=31),
        lease_seconds=30,
    )


@pytest.mark.asyncio
async def test_same_holder_reacquire_invalidates_old_writer_before_first_heartbeat(
    fixed_now: datetime,
) -> None:
    repository = InMemoryRepository()
    first = await repository.acquire_writer_lease(
        lease_name="runtime-writer",
        holder_id="shared-holder",
        now=fixed_now,
        lease_seconds=30,
    )
    assert first == 1
    assert await repository.heartbeat_runtime(
        holder_id="shared-holder",
        fence_token=first,
        now=fixed_now,
        last_error=None,
    )
    second = await repository.acquire_writer_lease(
        lease_name="runtime-writer",
        holder_id="shared-holder",
        now=fixed_now + timedelta(seconds=1),
        lease_seconds=30,
    )
    assert second == 2
    assert repository.runtime_state["writer_fence"] == second
    assert repository.runtime_state["heartbeat_at"] is None

    snapshot = make_snapshot(fixed_now)
    before_runtime = deepcopy(repository.runtime_state)
    assert not await repository.heartbeat_runtime(
        holder_id="shared-holder",
        fence_token=first,
        now=fixed_now + timedelta(seconds=1),
        last_error="stale heartbeat",
    )
    assert repository.runtime_state == before_runtime
    with pytest.raises(RuntimeError, match="RUNTIME_WRITER_FENCE_LOST"):
        await repository.publish_market_snapshot(snapshot=snapshot, writer_fence=first)
    with pytest.raises(RuntimeError, match="RUNTIME_WRITER_FENCE_LOST"):
        await repository.initialize_shadow_accounting(
            initial_cash_pusd=Decimal("200"),
            now=fixed_now + timedelta(seconds=1),
            writer_fence=first,
        )
    with pytest.raises(RuntimeError, match="RUNTIME_WRITER_FENCE_LOST"):
        await repository.set_account_unknown(
            reason="stale writer",
            now=fixed_now + timedelta(seconds=1),
            writer_fence=first,
        )
    assert repository.snapshot is None
    assert repository.accounting_snapshot is None
    assert repository.runtime_state == before_runtime

    await repository.publish_market_snapshot(snapshot=snapshot, writer_fence=second)
    await repository.initialize_shadow_accounting(
        initial_cash_pusd=Decimal("200"),
        now=fixed_now + timedelta(seconds=1),
        writer_fence=second,
    )
    await repository.set_account_unknown(
        reason="current writer",
        now=fixed_now + timedelta(seconds=1),
        writer_fence=second,
    )
    assert repository.snapshot == snapshot
    assert repository.accounting_snapshot is not None
    assert repository.runtime_state["account_state"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_shadow_sell_fill_preserves_unknown_pnl_evidence(fixed_now: datetime) -> None:
    repository, fence = await _armed_repository(fixed_now)
    assert repository.accounting_snapshot is not None
    repository.accounting_snapshot["pnl_known"] = False
    repository.runtime_state["pnl_known"] = False
    repository.positions = [
        {
            "condition_id": "condition-a",
            "token_id": "condition-a-yes",
            "quantity": Decimal("10"),
            "average_cost_pusd": Decimal("0.40"),
            "generation": 0,
            "observed_at": fixed_now,
        }
    ]
    managed, shadow = _shadow_submission(
        fixed_now,
        suffix="unknown-pnl-sell",
        side=OrderSide.SELL,
    )
    await repository.commit_shadow_submit(
        order=managed,
        shadow_order=shadow,
        now=fixed_now,
        writer_fence=fence,
    )
    observed_at = fixed_now + timedelta(seconds=1)
    book = PublicBookSnapshot(
        token_id=managed.intent.token_id,
        generation="unknown-pnl-sell",
        observed_at=observed_at,
        best_bid=managed.intent.price,
        best_ask=managed.intent.price + Decimal("0.01"),
        bid_quantity=Decimal("4"),
        ask_quantity=Decimal("4"),
    )
    fill = await ShadowExecutionPort(store=repository).simulate_cross(
        platform_order_id=managed.platform_order_id,
        observed_price=book.best_bid,
        available_quantity=book.bid_quantity,
        observed_at=observed_at,
        persist=False,
    )
    assert fill is not None
    updated = await repository.apply_shadow_fill(
        order=managed,
        fill=fill,
        book=book,
        now=observed_at,
        writer_fence=fence,
    )
    assert updated is not None and updated.status is OrderStatus.PARTIAL
    partial_shadow = repository.shadow_orders[managed.platform_order_id]
    assert partial_shadow.state == "PARTIAL"
    assert partial_shadow.remaining_quantity == Decimal("6")
    assert repository.accounting_snapshot["pnl_known"] is False

    completed_at = fixed_now + timedelta(seconds=2)
    completed_book = replace(
        book,
        generation="unknown-pnl-sell-completed",
        observed_at=completed_at,
        bid_quantity=Decimal("6"),
        ask_quantity=Decimal("6"),
    )
    completed_fill = await ShadowExecutionPort(store=repository).simulate_cross(
        platform_order_id=managed.platform_order_id,
        observed_price=completed_book.best_bid,
        available_quantity=completed_book.bid_quantity,
        observed_at=completed_at,
        persist=False,
    )
    assert completed_fill is not None and completed_fill.quantity == Decimal("6")
    completed = await repository.apply_shadow_fill(
        order=updated,
        fill=completed_fill,
        book=completed_book,
        now=completed_at,
        writer_fence=fence,
    )
    assert completed is not None and completed.status is OrderStatus.FILLED
    assert repository.shadow_orders[managed.platform_order_id].state == "FILLED"
    assert repository.shadow_orders[managed.platform_order_id].remaining_quantity == 0
    assert repository.accounting_snapshot["pnl_known"] is False
    assert (
        next(
            item["quantity"]
            for item in repository.positions
            if item["condition_id"] == managed.intent.condition_id
            and item["token_id"] == managed.intent.token_id
        )
        == 0
    )


@pytest.mark.asyncio
async def test_negative_shadow_sell_fill_is_rejected_before_any_memory_mutation(
    fixed_now: datetime,
) -> None:
    repository = InMemoryRepository()
    fence = await repository.acquire_writer_lease(
        lease_name="runtime-writer",
        holder_id="memory-projector-test",
        now=fixed_now,
        lease_seconds=30,
    )
    assert fence is not None
    assert await repository.heartbeat_runtime(
        holder_id="memory-projector-test",
        fence_token=fence,
        now=fixed_now,
        last_error=None,
    )
    await repository.initialize_shadow_accounting(
        initial_cash_pusd=Decimal("200"),
        now=fixed_now,
        writer_fence=fence,
    )
    intent = make_intent(
        fixed_now,
        side=OrderSide.SELL,
        quantity=Decimal("5"),
        max_loss_pusd=Decimal("2.5"),
    )
    port = ShadowExecutionPort(store=repository)
    submitted = await port.submit(intent)
    assert submitted.platform_order_id is not None
    managed = ManagedOrder(
        local_order_id="sell-order",
        intent=intent,
        status=OrderStatus.LIVE,
        platform_order_id=submitted.platform_order_id,
        updated_at=fixed_now,
    )
    await repository.put_managed_order(managed)
    repository.positions = [
        {
            "condition_id": intent.condition_id,
            "token_id": intent.token_id,
            "quantity": Decimal("2"),
            "average_cost_pusd": Decimal("0.50"),
            "generation": 0,
            "observed_at": fixed_now,
        }
    ]
    observed_at = fixed_now + timedelta(seconds=1)
    book = PublicBookSnapshot(
        token_id=intent.token_id,
        generation="negative-sell",
        observed_at=observed_at,
        best_bid=Decimal("0.51"),
        best_ask=Decimal("0.52"),
        bid_quantity=Decimal("5"),
        ask_quantity=Decimal("5"),
    )
    fill = await port.simulate_cross(
        platform_order_id=submitted.platform_order_id,
        observed_price=Decimal("0.51"),
        available_quantity=Decimal("5"),
        observed_at=observed_at,
        persist=False,
    )
    assert fill is not None
    before = deepcopy(
        {
            "runtime_state": repository.runtime_state,
            "book_generations": repository.book_generations,
            "positions": repository.positions,
            "managed_orders": repository.managed_orders,
            "orders": repository.orders,
            "shadow_orders": repository.shadow_orders,
            "shadow_fills": repository.shadow_fills,
            "outbox": repository.outbox,
            "loss_reservations": repository.loss_reservations,
            "accounting_snapshot": repository.accounting_snapshot,
        }
    )

    with pytest.raises(RuntimeError, match="SHADOW_SELL_EXCEEDS_POSITION"):
        await repository.apply_shadow_fill(
            order=managed,
            fill=fill,
            book=book,
            now=observed_at,
            writer_fence=fence,
        )

    after = {
        "runtime_state": repository.runtime_state,
        "book_generations": repository.book_generations,
        "positions": repository.positions,
        "managed_orders": repository.managed_orders,
        "orders": repository.orders,
        "shadow_orders": repository.shadow_orders,
        "shadow_fills": repository.shadow_fills,
        "outbox": repository.outbox,
        "loss_reservations": repository.loss_reservations,
        "accounting_snapshot": repository.accounting_snapshot,
    }
    assert after == before
