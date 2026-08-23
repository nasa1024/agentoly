from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agent_poly.adapters.polymarket_public import PublicBookSnapshot
from agent_poly.config import Environment, Settings
from agent_poly.domain.enums import Lifecycle, OrderSide
from agent_poly.domain.models import StrategyState
from agent_poly.persistence.memory import InMemoryRepository
from agent_poly.runtime.service import RuntimeService
from agent_poly.runtime.shadow import LiveCapabilityTripwire, ShadowExecutionPort
from tests.conftest import make_candidate, make_intent, make_signed_policy, make_snapshot


class Scanner:
    def __init__(self, snapshot) -> None:
        self.snapshot = snapshot
        self.calls = 0
        self.pinned_condition_ids: tuple[str, ...] = ()

    async def scan(self, *, now=None, policy=None, pinned_condition_ids=()):
        self.calls += 1
        self.pinned_condition_ids = pinned_condition_ids
        return self.snapshot


class BookScanner(Scanner):
    def __init__(self, snapshot) -> None:
        super().__init__(snapshot)
        self.books: dict[str, PublicBookSnapshot] = {}

    async def observe_book(self, token_id: str, *, now=None):
        return self.books[token_id]

    def set_books(
        self,
        *,
        generation: str,
        observed_at: datetime,
        ask: str = "0.49",
        bid: str = "0.48",
        quantity: str = "4",
    ) -> None:
        for candidate in self.snapshot.candidates:
            for token_id in candidate.token_ids:
                self.books[token_id] = PublicBookSnapshot(
                    token_id=token_id,
                    generation=f"{generation}:{token_id}",
                    observed_at=observed_at,
                    best_bid=Decimal(bid),
                    best_ask=Decimal(ask),
                    bid_quantity=Decimal(quantity),
                    ask_quantity=Decimal(quantity),
                )


class ShadowMemory:
    def __init__(self) -> None:
        self.orders = {}
        self.fills = []

    async def put_shadow_order(self, order) -> None:
        self.orders[order.platform_order_id] = order

    async def get_shadow_order_by_platform_id(self, platform_order_id):
        return self.orders.get(platform_order_id)

    async def put_shadow_fill(self, fill) -> None:
        self.fills.append(fill)


@pytest.mark.asyncio
async def test_runtime_uses_single_writer_fence_and_preserves_scan(fixed_now: datetime) -> None:
    repository = InMemoryRepository()
    repository.runtime_state["pnl_known"] = True
    scanner = Scanner(make_snapshot(fixed_now))
    settings = Settings(
        env=Environment.TEST,
        agent_enabled=False,
        market_scan_interval_seconds=2700,
    )
    runtime = RuntimeService(
        repository=repository,
        scanner=scanner,
        settings=settings,
        public_key=Ed25519PrivateKey.generate().public_key(),
        holder_id="runtime-one",
    )
    await runtime.acquire(now=fixed_now)
    await runtime.tick(now=fixed_now)
    assert scanner.calls == 1
    assert repository.snapshot is not None
    assert repository.runtime_state["writer_fence"] == 1
    assert repository.runtime_state["heartbeat_at"] == fixed_now
    assert repository.jobs == {}


@pytest.mark.asyncio
async def test_runtime_scan_pins_every_non_stopped_current_market(fixed_now: datetime) -> None:
    repository = InMemoryRepository()
    current = make_candidate(fixed_now, condition_id="current")
    stopped = make_candidate(fixed_now, condition_id="stopped")
    repository.strategies = {
        "current": StrategyState(
            strategy_id="current",
            condition_id=current.condition_id,
            lifecycle=Lifecycle.RUNNING,
            allocated_capital_pusd=Decimal("50"),
            expected_daily_pusd=current.expected_daily_pusd,
        ),
        "stopped": StrategyState(
            strategy_id="stopped",
            condition_id=stopped.condition_id,
            lifecycle=Lifecycle.STOPPED,
            allocated_capital_pusd=Decimal("50"),
            expected_daily_pusd=stopped.expected_daily_pusd,
            stopped_at=fixed_now - timedelta(days=1),
        ),
    }
    scanner = Scanner(make_snapshot(fixed_now, current))
    runtime = RuntimeService(
        repository=repository,
        scanner=scanner,
        settings=Settings(env=Environment.TEST, agent_enabled=False),
        public_key=Ed25519PrivateKey.generate().public_key(),
        holder_id="runtime-one",
    )

    await runtime.acquire(now=fixed_now)
    await runtime.tick(now=fixed_now)

    assert scanner.pinned_condition_ids == ("current",)


@pytest.mark.asyncio
async def test_empty_scan_fails_closed_without_erasing_previous_snapshot(
    fixed_now: datetime,
) -> None:
    repository = InMemoryRepository()
    previous = make_snapshot(fixed_now)
    await repository.seed_snapshot(previous)
    empty = previous.model_copy(update={"snapshot_id": "empty", "candidates": ()})
    runtime = RuntimeService(
        repository=repository,
        scanner=Scanner(empty),
        settings=Settings(env=Environment.TEST),
        public_key=Ed25519PrivateKey.generate().public_key(),
        holder_id="runtime-one",
    )
    await runtime.acquire(now=fixed_now)
    await runtime.tick(now=fixed_now)
    assert repository.snapshot == previous
    assert repository.runtime_state["last_error"].startswith("RuntimeError")


@pytest.mark.asyncio
async def test_runtime_queues_only_policy_eligible_candidates(fixed_now: datetime) -> None:
    repository = InMemoryRepository()
    eligible = make_candidate(fixed_now, condition_id="eligible")
    ineligible = make_candidate(fixed_now, condition_id="neg-risk").model_copy(
        update={"neg_risk": True}
    )
    snapshot = make_snapshot(fixed_now, ineligible, eligible)
    signed, private = make_signed_policy(fixed_now)
    await repository.install_policy(signed_policy=signed, signature_valid=True)
    runtime = RuntimeService(
        repository=repository,
        scanner=Scanner(snapshot),
        settings=Settings(env=Environment.TEST, agent_enabled=True),
        public_key=private.public_key(),
        holder_id="runtime-one",
    )
    await runtime.acquire(now=fixed_now)
    await runtime.tick(now=fixed_now)

    assert len(repository.jobs) == 1
    job = next(iter(repository.jobs.values()))
    assert tuple(item.condition_id for item in job.snapshot.candidates) == ("eligible",)


@pytest.mark.asyncio
async def test_runtime_job_includes_current_portfolio_and_fresh_retained_markets(
    fixed_now: datetime,
) -> None:
    repository = InMemoryRepository()
    current = tuple(
        make_candidate(fixed_now, condition_id=f"current-{index}", expected_daily=str(index + 1))
        for index in range(3)
    )
    incoming = make_candidate(fixed_now, condition_id="incoming", expected_daily="8")
    repository.snapshot = make_snapshot(fixed_now, incoming)
    repository.markets = {item.condition_id: item for item in (*current, incoming)}
    repository.strategies = {
        item.condition_id: StrategyState(
            strategy_id=f"strategy-{item.condition_id}",
            condition_id=item.condition_id,
            lifecycle=Lifecycle.RUNNING,
            allocated_capital_pusd=Decimal("50"),
            expected_daily_pusd=item.expected_daily_pusd,
        )
        for item in current
    }
    signed, private = make_signed_policy(fixed_now)
    await repository.install_policy(signed_policy=signed, signature_valid=True)
    runtime = RuntimeService(
        repository=repository,
        scanner=Scanner(repository.snapshot),
        settings=Settings(env=Environment.TEST, agent_enabled=True),
        public_key=private.public_key(),
        holder_id="runtime-one",
    )

    await runtime._queue_job_if_due(fixed_now)

    job = next(iter(repository.jobs.values()))
    assert job.snapshot.current_condition_ids == tuple(item.condition_id for item in current)
    assert tuple(item.condition_id for item in job.snapshot.candidates) == (
        "current-0",
        "current-1",
        "current-2",
        "incoming",
    )


@pytest.mark.asyncio
async def test_runtime_does_not_offer_stale_current_market_as_retainable_candidate(
    fixed_now: datetime,
) -> None:
    repository = InMemoryRepository()
    stale = make_candidate(
        fixed_now - timedelta(minutes=6),
        condition_id="stale-current",
    )
    incoming = make_candidate(fixed_now, condition_id="incoming", expected_daily="8")
    repository.snapshot = make_snapshot(fixed_now, incoming)
    repository.markets = {item.condition_id: item for item in (stale, incoming)}
    repository.strategies["stale-current"] = StrategyState(
        strategy_id="strategy-stale",
        condition_id="stale-current",
        lifecycle=Lifecycle.RUNNING,
        allocated_capital_pusd=Decimal("50"),
        expected_daily_pusd=stale.expected_daily_pusd,
    )
    signed, private = make_signed_policy(fixed_now)
    await repository.install_policy(signed_policy=signed, signature_valid=True)
    runtime = RuntimeService(
        repository=repository,
        scanner=Scanner(repository.snapshot),
        settings=Settings(env=Environment.TEST, agent_enabled=True),
        public_key=private.public_key(),
        holder_id="runtime-one",
    )

    await runtime._queue_job_if_due(fixed_now)

    job = next(iter(repository.jobs.values()))
    assert job.snapshot.current_condition_ids == ("stale-current",)
    assert tuple(item.condition_id for item in job.snapshot.candidates) == ("incoming",)


@pytest.mark.asyncio
async def test_runtime_treats_agent_job_budget_as_expected_throttle(
    fixed_now: datetime,
) -> None:
    repository = InMemoryRepository()
    snapshot = make_snapshot(fixed_now)
    await repository.seed_snapshot(snapshot)
    signed, private = make_signed_policy(fixed_now)
    await repository.install_policy(signed_policy=signed, signature_valid=True)
    await repository.create_agent_job(
        snapshot=snapshot,
        requested_by="existing",
        idempotency_key="existing-job",
        now=fixed_now - timedelta(hours=1),
        max_jobs_since=fixed_now - timedelta(hours=24),
        max_jobs=1,
    )
    runtime = RuntimeService(
        repository=repository,
        scanner=Scanner(snapshot),
        settings=Settings(
            env=Environment.TEST,
            agent_enabled=True,
            agent_max_jobs_24h=1,
        ),
        public_key=private.public_key(),
        holder_id="runtime-one",
    )

    await runtime.acquire(now=fixed_now)
    await runtime.tick(now=fixed_now)
    await runtime.tick(now=fixed_now + timedelta(seconds=2))

    assert len(repository.jobs) == 1
    assert repository.runtime_state["last_error"] is None


@pytest.mark.asyncio
async def test_shadow_execution_has_no_live_client_or_heartbeat_surface(
    fixed_now: datetime,
) -> None:
    store = ShadowMemory()
    port = ShadowExecutionPort(store=store)
    result = await port.submit(make_intent(fixed_now))
    assert result.accepted and result.platform_order_id
    assert not hasattr(port, "heartbeat")
    assert not hasattr(port, "client")
    with pytest.raises(AssertionError, match="LIVE_CAPABILITY"):
        forbidden = LiveCapabilityTripwire().place_order
        assert forbidden is None


@pytest.mark.asyncio
async def test_shadow_partial_fill_and_confirmed_local_cancel(fixed_now: datetime) -> None:
    store = ShadowMemory()
    port = ShadowExecutionPort(store=store)
    submitted = await port.submit(make_intent(fixed_now, side=OrderSide.BUY))
    assert submitted.platform_order_id is not None
    fill = await port.simulate_cross(
        platform_order_id=submitted.platform_order_id,
        observed_price=Decimal("0.49"),
        available_quantity=Decimal("4"),
        observed_at=fixed_now,
    )
    assert fill is not None and fill.quantity == Decimal("4")
    assert store.orders[submitted.platform_order_id].state == "PARTIAL"
    cancelled = await port.cancel(submitted.platform_order_id)
    assert cancelled.confirmed
    assert store.orders[submitted.platform_order_id].state == "CANCELLED"


@pytest.mark.asyncio
async def test_runtime_places_two_shadow_buy_slots_after_agent_rotation(
    fixed_now: datetime,
) -> None:
    repository = InMemoryRepository()
    candidate = make_candidate(fixed_now)
    await repository.seed_snapshot(make_snapshot(fixed_now, candidate))
    signed, private = make_signed_policy(fixed_now)
    await repository.install_policy(signed_policy=signed, signature_valid=True)
    from agent_poly.domain.enums import Lifecycle
    from agent_poly.domain.models import StrategyState

    repository.strategies["strategy-1"] = StrategyState(
        strategy_id="strategy-1",
        condition_id=candidate.condition_id,
        lifecycle=Lifecycle.RUNNING,
        allocated_capital_pusd=Decimal("50"),
        expected_daily_pusd=candidate.expected_daily_pusd,
    )
    settings = Settings(
        env=Environment.TEST,
        shadow_execution_enabled=True,
        shadow_geo_allowed=True,
    )
    runtime = RuntimeService(
        repository=repository,
        scanner=Scanner(make_snapshot(fixed_now, candidate)),
        settings=settings,
        public_key=private.public_key(),
        holder_id="runtime-one",
    )
    await runtime.acquire(now=fixed_now)
    # The first tick establishes the internal runtime heartbeat; it must not place a BUY.
    await runtime.tick(now=fixed_now)
    assert repository.managed_orders == {}
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    orders = tuple(repository.managed_orders.values())
    assert len(orders) == 2
    assert {order.intent.token_id for order in orders} == set(candidate.token_ids)
    assert all(order.status.value == "LIVE" for order in orders)
    assert sum((order.reservation_pusd for order in orders), Decimal("0")) <= Decimal("50")
    assert all(order.platform_order_id.startswith("shadow-") for order in orders)
    platform_ids = {order.platform_order_id for order in orders}
    await runtime.tick(now=fixed_now + timedelta(seconds=4))
    assert {order.platform_order_id for order in repository.managed_orders.values()} == platform_ids
    assert all(order.status.value == "LIVE" for order in repository.managed_orders.values())


@pytest.mark.asyncio
async def test_runtime_book_generation_is_fresh_partial_and_consumed_once(
    fixed_now: datetime,
) -> None:
    repository = InMemoryRepository()
    candidate = make_candidate(fixed_now)
    snapshot = make_snapshot(fixed_now, candidate)
    await repository.seed_snapshot(snapshot)
    signed, private = make_signed_policy(fixed_now)
    await repository.install_policy(signed_policy=signed, signature_valid=True)
    from agent_poly.domain.enums import Lifecycle
    from agent_poly.domain.models import StrategyState

    repository.strategies["strategy-1"] = StrategyState(
        strategy_id="strategy-1",
        condition_id=candidate.condition_id,
        lifecycle=Lifecycle.RUNNING,
        allocated_capital_pusd=Decimal("50"),
        expected_daily_pusd=candidate.expected_daily_pusd,
    )
    scanner = BookScanner(snapshot)
    runtime = RuntimeService(
        repository=repository,
        scanner=scanner,
        settings=Settings(
            env=Environment.TEST,
            shadow_execution_enabled=True,
            shadow_geo_allowed=True,
        ),
        public_key=private.public_key(),
        holder_id="runtime-one",
    )
    await runtime.acquire(now=fixed_now)
    await runtime.tick(now=fixed_now)
    await runtime.tick(now=fixed_now + timedelta(seconds=2))

    # A pre-order generation cannot fill an order.
    scanner.set_books(generation="old", observed_at=fixed_now + timedelta(seconds=1))
    await runtime.tick(now=fixed_now + timedelta(seconds=3))
    assert repository.shadow_fills == []

    scanner.set_books(generation="g1", observed_at=fixed_now + timedelta(seconds=4))
    await runtime.tick(now=fixed_now + timedelta(seconds=5))
    assert len(repository.shadow_fills) == 2
    assert all(order.status.value == "PARTIAL" for order in repository.managed_orders.values())
    assert sum((Decimal(str(item["quantity"])) for item in repository.positions), Decimal("0")) == 8
    assert repository.accounting_snapshot["cash_pusd"] == Decimal("196.08")

    # Recreating RuntimeService simulates a process restart. The durable generation ledger
    # still prevents the same book liquidity from being consumed twice.
    restarted = RuntimeService(
        repository=repository,
        scanner=scanner,
        settings=Settings(
            env=Environment.TEST,
            shadow_execution_enabled=True,
            shadow_geo_allowed=True,
        ),
        public_key=private.public_key(),
        holder_id="runtime-one",
    )
    await restarted.acquire(now=fixed_now + timedelta(seconds=6))
    await restarted.tick(now=fixed_now + timedelta(seconds=7))
    assert len(repository.shadow_fills) == 2

    scanner.set_books(
        generation="g2",
        observed_at=fixed_now + timedelta(seconds=8),
        quantity="100",
    )
    await restarted.tick(now=fixed_now + timedelta(seconds=9))
    assert len(repository.shadow_fills) == 4
    assert all(order.status.value == "FILLED" for order in repository.managed_orders.values())
    assert repository.loss_reservations == {}
    assert repository.accounting_snapshot["cash_pusd"] == Decimal("151.00")

    # CLOSE_ONLY creates position-backed SELLs only, then transitions to STOPPED when flat.
    repository.strategies["strategy-1"] = repository.strategies["strategy-1"].model_copy(
        update={"lifecycle": Lifecycle.CLOSE_ONLY}
    )
    scanner.set_books(generation="g3", observed_at=fixed_now + timedelta(seconds=10))
    await restarted.tick(now=fixed_now + timedelta(seconds=11))
    sell_orders = [
        order for order in repository.managed_orders.values() if order.intent.side is OrderSide.SELL
    ]
    assert len(sell_orders) == 2
    assert all(order.status.value == "LIVE" for order in sell_orders)
    scanner.set_books(
        generation="g4",
        observed_at=fixed_now + timedelta(seconds=12),
        ask="0.52",
        bid="0.51",
        quantity="100",
    )
    await restarted.tick(now=fixed_now + timedelta(seconds=13))
    assert all(
        repository.managed_orders[order.local_order_id].status.value == "FILLED"
        for order in sell_orders
    )
    assert all(Decimal(str(item["quantity"])) == 0 for item in repository.positions)
    assert repository.strategies["strategy-1"].lifecycle is Lifecycle.STOPPED
    assert repository.strategies["strategy-1"].stopped_at == fixed_now + timedelta(seconds=13)
    assert repository.accounting_snapshot["cash_pusd"] == Decimal("200.00")


@pytest.mark.asyncio
async def test_runtime_stale_book_does_not_fill(fixed_now: datetime) -> None:
    repository = InMemoryRepository()
    candidate = make_candidate(fixed_now)
    snapshot = make_snapshot(fixed_now, candidate)
    await repository.seed_snapshot(snapshot)
    signed, private = make_signed_policy(fixed_now)
    await repository.install_policy(signed_policy=signed, signature_valid=True)
    from agent_poly.domain.enums import Lifecycle
    from agent_poly.domain.models import StrategyState

    repository.strategies["strategy-1"] = StrategyState(
        strategy_id="strategy-1",
        condition_id=candidate.condition_id,
        lifecycle=Lifecycle.RUNNING,
        allocated_capital_pusd=Decimal("50"),
        expected_daily_pusd=candidate.expected_daily_pusd,
    )
    scanner = BookScanner(snapshot)
    runtime = RuntimeService(
        repository=repository,
        scanner=scanner,
        settings=Settings(
            env=Environment.TEST,
            shadow_execution_enabled=True,
            shadow_geo_allowed=True,
        ),
        public_key=private.public_key(),
        holder_id="runtime-one",
    )
    await runtime.acquire(now=fixed_now)
    await runtime.tick(now=fixed_now)
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    scanner.set_books(generation="stale", observed_at=fixed_now + timedelta(seconds=3))
    await runtime.tick(now=fixed_now + timedelta(seconds=14))
    assert repository.shadow_fills == []
