from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agent_poly.adapters.polymarket_public import PublicBookSnapshot
from agent_poly.config import Environment, Settings
from agent_poly.domain.enums import Lifecycle, OrderSide, OrderStatus
from agent_poly.domain.models import ManagedOrder, StrategyState
from agent_poly.domain.risk import RiskEngine
from agent_poly.persistence.memory import InMemoryRepository
from agent_poly.runtime.execution import ShadowExecutionService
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


class FailingScanner(Scanner):
    async def scan(self, *, now=None, policy=None, pinned_condition_ids=()):
        self.calls += 1
        raise RuntimeError("injected public scan failure")


class NeverReturningScanner(Scanner):
    def __init__(self, snapshot) -> None:
        super().__init__(snapshot)
        self.cancelled = False

    async def scan(self, *, now=None, policy=None, pinned_condition_ids=()):
        self.calls += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class BookScanner(Scanner):
    def __init__(self, snapshot) -> None:
        super().__init__(snapshot)
        self.books: dict[str, PublicBookSnapshot] = {}
        self.book_calls: dict[str, int] = {}

    async def observe_book(self, token_id: str, *, now=None):
        self.book_calls[token_id] = self.book_calls.get(token_id, 0) + 1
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


class BlockingBookScanner(BookScanner):
    def __init__(self, snapshot, *, expected_concurrency: int = 2) -> None:
        super().__init__(snapshot)
        self.expected_concurrency = expected_concurrency
        self.release_books = asyncio.Event()
        self.concurrent_books = asyncio.Event()
        self.active_book_calls = 0
        self.max_active_book_calls = 0
        self.cancelled_book_calls = 0

    async def observe_book(self, token_id: str, *, now=None):
        self.book_calls[token_id] = self.book_calls.get(token_id, 0) + 1
        self.active_book_calls += 1
        self.max_active_book_calls = max(self.max_active_book_calls, self.active_book_calls)
        if self.active_book_calls >= self.expected_concurrency:
            self.concurrent_books.set()
        try:
            await self.release_books.wait()
            return self.books[token_id]
        except asyncio.CancelledError:
            self.cancelled_book_calls += 1
            raise
        finally:
            self.active_book_calls -= 1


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


class CapturingRiskEngine(RiskEngine):
    def __init__(self) -> None:
        self.calls = []

    def evaluate(self, intent, risk):
        self.calls.append((intent, risk))
        return super().evaluate(intent, risk)


class FailingPairSubmitRepository(InMemoryRepository):
    def __init__(self) -> None:
        super().__init__()
        self.pair_submit_calls = 0

    async def commit_shadow_submit_pair(self, **kwargs):
        self.pair_submit_calls += 1
        raise RuntimeError("INJECTED_PAIR_SUBMIT_FAILURE")


class FailingCancelRepository(InMemoryRepository):
    def __init__(self) -> None:
        super().__init__()
        self.fail_next_cancel = False
        self.cancel_calls = 0

    async def commit_shadow_cancel(self, **kwargs):
        self.cancel_calls += 1
        if self.fail_next_cancel:
            self.fail_next_cancel = False
            raise RuntimeError("INJECTED_CANCEL_FAILURE")
        return await super().commit_shadow_cancel(**kwargs)


class FailingSingleSubmitRepository(InMemoryRepository):
    def __init__(self, *, fail_call: int) -> None:
        super().__init__()
        self._fail_call = fail_call
        self.submit_calls = 0

    async def commit_shadow_submit(self, **kwargs):
        self.submit_calls += 1
        if self.submit_calls == self._fail_call:
            raise RuntimeError("INJECTED_SINGLE_SUBMIT_FAILURE")
        return await super().commit_shadow_submit(**kwargs)


async def _running_runtime(
    fixed_now: datetime,
    *,
    candidate=None,
    repository=None,
    scanner=None,
    lifecycle: Lifecycle = Lifecycle.RUNNING,
    runtime_settings: Settings | None = None,
):
    repository = repository or InMemoryRepository()
    candidate = candidate or make_candidate(fixed_now)
    snapshot = make_snapshot(fixed_now, candidate)
    await repository.seed_snapshot(snapshot)
    signed, private = make_signed_policy(fixed_now)
    await repository.install_policy(signed_policy=signed, signature_valid=True)
    repository.strategies["strategy-1"] = StrategyState(
        strategy_id="strategy-1",
        condition_id=candidate.condition_id,
        lifecycle=lifecycle,
        allocated_capital_pusd=Decimal("50"),
        expected_daily_pusd=candidate.expected_daily_pusd,
    )
    scanner = scanner or Scanner(snapshot)
    runtime = RuntimeService(
        repository=repository,
        scanner=scanner,
        settings=runtime_settings
        or Settings(
            env=Environment.TEST,
            agent_enabled=False,
            shadow_execution_enabled=True,
            shadow_geo_allowed=True,
        ),
        public_key=private.public_key(),
        holder_id="runtime-one",
    )
    await runtime.acquire(now=fixed_now)
    await runtime.tick(now=fixed_now)
    return repository, runtime, scanner, candidate


def test_open_pair_must_remain_inside_current_modeled_reward_band(
    fixed_now: datetime,
) -> None:
    token_ids = ("condition-a-yes", "condition-a-no")
    orders = [
        ManagedOrder(
            local_order_id=f"local-{token_id}",
            intent=make_intent(
                fixed_now,
                token_id=token_id,
                price=Decimal("0.49"),
                quantity=Decimal("50"),
            ),
            status=OrderStatus.LIVE,
            platform_order_id=f"shadow-{token_id}",
            updated_at=fixed_now,
        )
        for token_id in token_ids
    ]

    assert ShadowExecutionService._open_pair_matches_target(
        orders,
        token_ids=token_ids,
        token_midpoints=(Decimal("0.50"), Decimal("0.50")),
        reward_max_spread=Decimal("0.03"),
        target_prices=(Decimal("0.49"), Decimal("0.49")),
        target_quantity=Decimal("50"),
    )
    assert not ShadowExecutionService._open_pair_matches_target(
        orders,
        token_ids=token_ids,
        token_midpoints=(Decimal("0.52"), Decimal("0.48")),
        reward_max_spread=Decimal("0.03"),
        target_prices=(Decimal("0.49"), Decimal("0.49")),
        target_quantity=Decimal("50"),
    )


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
async def test_runtime_acquire_restores_fresh_immutable_snapshot_scan_cadence(
    fixed_now: datetime,
) -> None:
    repository = InMemoryRepository()
    snapshot = make_snapshot(fixed_now)
    await repository.seed_snapshot(snapshot)
    scanner = Scanner(snapshot)
    runtime = RuntimeService(
        repository=repository,
        scanner=scanner,
        settings=Settings(env=Environment.TEST, agent_enabled=False),
        public_key=Ed25519PrivateKey.generate().public_key(),
        holder_id="runtime-one",
    )

    await runtime.acquire(now=fixed_now + timedelta(seconds=1))
    await runtime.tick(now=fixed_now + timedelta(seconds=1))

    assert runtime._last_scan_success == snapshot.generated_at  # noqa: SLF001
    assert scanner.calls == 0
    assert repository.snapshot == snapshot


@pytest.mark.asyncio
async def test_runtime_restart_inherits_public_scan_base_backoff(fixed_now: datetime) -> None:
    repository = InMemoryRepository()
    failed = FailingScanner(make_snapshot(fixed_now))
    settings = Settings(env=Environment.TEST, agent_enabled=False)
    first = RuntimeService(
        repository=repository,
        scanner=failed,
        settings=settings,
        public_key=Ed25519PrivateKey.generate().public_key(),
        holder_id="runtime-one",
    )
    await first.acquire(now=fixed_now)
    await first.tick(now=fixed_now)
    assert failed.calls == 1
    assert "PUBLIC_SCAN_FAILED" in repository.runtime_state["last_error"]

    recovered = Scanner(make_snapshot(fixed_now))
    restarted_at = fixed_now + timedelta(seconds=1)
    restarted = RuntimeService(
        repository=repository,
        scanner=recovered,
        settings=settings,
        public_key=Ed25519PrivateKey.generate().public_key(),
        holder_id="runtime-one",
    )
    await restarted.acquire(now=restarted_at)
    await restarted.tick(now=restarted_at)

    assert recovered.calls == 0
    assert restarted._scan_failure_count == 1  # noqa: SLF001
    assert restarted._last_scan_attempt == restarted_at  # noqa: SLF001
    assert "PUBLIC_SCAN_RETRY_BACKOFF" in repository.runtime_state["last_error"]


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
    previous = make_snapshot(fixed_now).model_copy(
        update={"generated_at": fixed_now - timedelta(seconds=2700)}
    )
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
    candidate = make_candidate(fixed_now, midpoint="0.20")
    await repository.seed_snapshot(make_snapshot(fixed_now, candidate))
    signed, private = make_signed_policy(fixed_now)
    await repository.install_policy(signed_policy=signed, signature_valid=True)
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
    assert {order.intent.quantity for order in orders} == {Decimal("50")}
    assert orders[0].intent.quantity * sum(candidate.token_midpoints, Decimal("0")) == Decimal("50")
    assert sum((order.reservation_pusd for order in orders), Decimal("0")) <= Decimal("50")
    assert all(order.platform_order_id.startswith("shadow-") for order in orders)
    assert repository.shadow_fills == []
    platform_ids = {order.platform_order_id for order in orders}
    await runtime.tick(now=fixed_now + timedelta(seconds=4))
    assert {order.platform_order_id for order in repository.managed_orders.values()} == platform_ids
    assert all(order.status.value == "LIVE" for order in repository.managed_orders.values())


@pytest.mark.asyncio
async def test_same_tick_second_buy_observes_first_buy_exposure(fixed_now: datetime) -> None:
    candidate = make_candidate(fixed_now).model_copy(update={"event_group": "event-one"})
    repository, runtime, _, _ = await _running_runtime(fixed_now, candidate=candidate)
    capturing_risk = CapturingRiskEngine()
    runtime._execution._risk = capturing_risk  # noqa: SLF001

    await runtime.tick(now=fixed_now + timedelta(seconds=2))

    assert len(capturing_risk.calls) == 2
    first_intent, first_risk = capturing_risk.calls[0]
    _, second_risk = capturing_risk.calls[1]
    first_reservation = first_intent.max_loss_pusd
    assert first_risk.total_exposure_pusd == Decimal("0")
    assert second_risk.available_capital_pusd == Decimal("200") - first_reservation
    assert second_risk.total_exposure_pusd == first_reservation
    assert second_risk.market_exposure_pusd == first_reservation
    assert second_risk.event_group_exposure_pusd == first_reservation


@pytest.mark.asyncio
async def test_atomic_buy_pair_submit_failure_leaves_no_partial_state(
    fixed_now: datetime,
) -> None:
    repository = FailingPairSubmitRepository()
    repository, runtime, _, _ = await _running_runtime(
        fixed_now,
        repository=repository,
    )
    generation_before = repository.runtime_state["open_orders_generation"]

    await runtime.tick(now=fixed_now + timedelta(seconds=2))

    assert repository.pair_submit_calls == 1
    assert repository.managed_orders == {}
    assert repository.shadow_orders == {}
    assert repository.loss_reservations == {}
    assert repository.outbox == []
    assert repository.runtime_state["open_orders_generation"] == generation_before


@pytest.mark.asyncio
async def test_cancel_unknown_freezes_later_strategies_in_the_same_tick(
    fixed_now: datetime,
) -> None:
    first = make_candidate(fixed_now, condition_id="condition-a")
    second = make_candidate(fixed_now, condition_id="condition-b")
    repository = FailingCancelRepository()
    repository, runtime, _, _ = await _running_runtime(
        fixed_now,
        candidate=first,
        repository=repository,
    )
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    assert len(repository.managed_orders) == 2

    await repository.seed_snapshot(
        make_snapshot(fixed_now, first, second).model_copy(update={"snapshot_id": "snapshot-2"})
    )
    repository.strategies["strategy-1"] = repository.strategies["strategy-1"].model_copy(
        update={"lifecycle": Lifecycle.PAUSED}
    )
    repository.strategies["strategy-2"] = StrategyState(
        strategy_id="strategy-2",
        condition_id=second.condition_id,
        lifecycle=Lifecycle.RUNNING,
        allocated_capital_pusd=Decimal("50"),
        expected_daily_pusd=second.expected_daily_pusd,
    )
    repository.fail_next_cancel = True

    await runtime.tick(now=fixed_now + timedelta(seconds=4))

    assert repository.runtime_state["account_state"] == "UNKNOWN"
    assert repository.cancel_calls >= 1
    assert not any(
        order.intent.strategy_id == "strategy-2" for order in repository.managed_orders.values()
    )


@pytest.mark.asyncio
async def test_consecutive_scan_failures_use_bounded_retry_backoff(
    fixed_now: datetime,
) -> None:
    repository = InMemoryRepository()
    snapshot = make_snapshot(fixed_now)
    scanner = FailingScanner(snapshot)
    runtime = RuntimeService(
        repository=repository,
        scanner=scanner,
        settings=Settings(
            env=Environment.TEST,
            agent_enabled=False,
            market_scan_retry_base_seconds=5,
            market_scan_retry_max_seconds=12,
        ),
        public_key=Ed25519PrivateKey.generate().public_key(),
        holder_id="runtime-one",
    )
    await runtime.acquire(now=fixed_now)

    await runtime.tick(now=fixed_now)
    assert scanner.calls == 1
    assert runtime._scan_failure_count == 1  # noqa: SLF001
    assert runtime._last_scan_success is None  # noqa: SLF001

    # Failure 1 waits 5s; failure 2 waits 10s. Poll ticks inside those windows must not issue
    # another full public scan, but they retain a fail-closed runtime error.
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    assert scanner.calls == 1
    assert "PUBLIC_SCAN_RETRY_BACKOFF" in repository.runtime_state["last_error"]
    await runtime.tick(now=fixed_now + timedelta(seconds=5))
    assert scanner.calls == 2
    await runtime.tick(now=fixed_now + timedelta(seconds=14))
    assert scanner.calls == 2
    await runtime.tick(now=fixed_now + timedelta(seconds=15))
    assert scanner.calls == 3

    # The next exponential delay would be 20s, but the configured cap makes it 12s.
    await runtime.tick(now=fixed_now + timedelta(seconds=26))
    assert scanner.calls == 3
    await runtime.tick(now=fixed_now + timedelta(seconds=27))
    assert scanner.calls == 4
    assert runtime._scan_failure_count == 4  # noqa: SLF001

    recovered = Scanner(snapshot)
    runtime._scanner = recovered  # noqa: SLF001
    await runtime.tick(now=fixed_now + timedelta(seconds=39))
    assert recovered.calls == 1
    assert runtime._last_scan_success == fixed_now + timedelta(seconds=39)  # noqa: SLF001
    assert runtime._last_scan_attempt == fixed_now + timedelta(seconds=39)  # noqa: SLF001
    assert runtime._scan_failure_count == 0  # noqa: SLF001
    assert repository.runtime_state["last_error"] is None

    # A success clears the failure cadence completely: the next scan is governed only by the
    # ordinary 2700s success interval, then becomes due exactly at its boundary.
    await runtime._scan_if_due(  # noqa: SLF001
        fixed_now + timedelta(seconds=39 + 2699)
    )
    assert recovered.calls == 1
    boundary = fixed_now + timedelta(seconds=39 + 2700)
    # This private-method cadence test skips the normal two-second tick loop for 45 minutes, so
    # reacquire a fresh writer epoch before invoking the due scan directly.
    await runtime.acquire(now=boundary)
    await runtime._scan_if_due(boundary)  # noqa: SLF001
    assert recovered.calls == 2


def test_market_scan_retry_configuration_is_bounded() -> None:
    settings = Settings(env=Environment.TEST)
    assert settings.market_scan_timeout_seconds == 20
    assert settings.market_scan_retry_base_seconds == 30
    assert settings.market_scan_retry_max_seconds == 300
    assert settings.book_poll_concurrency == 4
    assert settings.book_poll_batch_timeout_seconds == 8

    with pytest.raises(ValueError, match="retry max must be at least the retry base"):
        Settings(
            env=Environment.TEST,
            market_scan_retry_base_seconds=60,
            market_scan_retry_max_seconds=30,
        )
    with pytest.raises(ValueError, match="book poll batch timeout must be shorter"):
        Settings(
            env=Environment.TEST,
            writer_lease_seconds=10,
            book_poll_batch_timeout_seconds=10,
        )
    with pytest.raises(ValueError, match="market scan timeout must leave at least 5 seconds"):
        Settings(
            env=Environment.TEST,
            writer_lease_seconds=30,
            market_scan_timeout_seconds=26,
        )


@pytest.mark.asyncio
async def test_full_scan_timeout_is_cancelled_and_existing_liquidity_stays_fail_closed(
    fixed_now: datetime,
) -> None:
    settings = Settings(
        env=Environment.TEST,
        agent_enabled=False,
        shadow_execution_enabled=True,
        shadow_geo_allowed=True,
        market_scan_timeout_seconds=1,
    )
    repository, runtime, _, _ = await _running_runtime(
        fixed_now,
        runtime_settings=settings,
    )
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    assert any(order.status is OrderStatus.LIVE for order in repository.managed_orders.values())

    scanner = NeverReturningScanner(make_snapshot(fixed_now))
    runtime._scanner = scanner  # noqa: SLF001
    runtime._last_scan_success = None  # noqa: SLF001
    loop = asyncio.get_running_loop()
    started = loop.time()

    await runtime.tick(now=fixed_now + timedelta(seconds=4))

    assert loop.time() - started < 2
    assert scanner.calls == 1
    assert scanner.cancelled is True
    assert runtime._scan_failure_count == 1  # noqa: SLF001
    assert "PUBLIC_SCAN_TIMEOUT" in repository.runtime_state["last_error"]
    assert all(
        order.status is OrderStatus.CANCELLED for order in repository.managed_orders.values()
    )


@pytest.mark.asyncio
async def test_due_scan_failure_still_cancels_existing_liquidity(
    fixed_now: datetime,
) -> None:
    repository, runtime, _, candidate = await _running_runtime(fixed_now)
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    assert (
        len(
            [
                order
                for order in repository.managed_orders.values()
                if order.status is OrderStatus.LIVE
            ]
        )
        == 2
    )

    runtime._scanner = FailingScanner(make_snapshot(fixed_now, candidate))  # noqa: SLF001
    runtime._last_scan_success = None  # noqa: SLF001
    await runtime.tick(now=fixed_now + timedelta(seconds=4))

    assert repository.runtime_state["last_error"].endswith(":CONTROL_PLANE")
    assert all(
        order.status is OrderStatus.CANCELLED for order in repository.managed_orders.values()
    )


@pytest.mark.asyncio
async def test_stale_runtime_heartbeat_cancels_existing_orders(
    fixed_now: datetime,
) -> None:
    repository, runtime, _, _ = await _running_runtime(fixed_now)
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    repository.runtime_state["heartbeat_at"] = fixed_now - timedelta(minutes=5)

    await runtime.tick(now=fixed_now + timedelta(seconds=4))

    assert all(
        order.status is OrderStatus.CANCELLED for order in repository.managed_orders.values()
    )


@pytest.mark.asyncio
async def test_close_only_reuses_one_position_sell_per_token_across_ticks(
    fixed_now: datetime,
) -> None:
    repository = InMemoryRepository()
    candidate = make_candidate(fixed_now)
    repository.positions = [
        {
            "condition_id": candidate.condition_id,
            "token_id": token_id,
            "quantity": Decimal("10"),
            "average_cost_pusd": Decimal("0.49"),
            "generation": 0,
            "observed_at": fixed_now,
        }
        for token_id in candidate.token_ids
    ]
    repository, runtime, _, _ = await _running_runtime(
        fixed_now,
        candidate=candidate,
        repository=repository,
        lifecycle=Lifecycle.CLOSE_ONLY,
    )

    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    first_sells = [
        order
        for order in repository.managed_orders.values()
        if order.intent.side is OrderSide.SELL and order.status.value == "LIVE"
    ]
    assert len(first_sells) == 2
    first_ids = {order.platform_order_id for order in first_sells}

    await runtime.tick(now=fixed_now + timedelta(seconds=4))
    second_sells = [
        order
        for order in repository.managed_orders.values()
        if order.intent.side is OrderSide.SELL and order.status.value == "LIVE"
    ]
    assert len(second_sells) == 2
    assert {order.platform_order_id for order in second_sells} == first_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["missing", "stale", "unavailable"])
async def test_missing_or_stale_candidate_evidence_cancels_existing_reward_buys(
    fixed_now: datetime,
    evidence: str,
) -> None:
    repository, runtime, _, candidate = await _running_runtime(fixed_now)
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    assert (
        len([order for order in repository.managed_orders.values() if order.status.value == "LIVE"])
        == 2
    )

    if evidence == "missing":
        repository.markets = {}
    elif evidence == "stale":
        stale_at = fixed_now - timedelta(seconds=400)
        repository.markets[candidate.condition_id] = candidate.model_copy(
            update={"market_data_at": stale_at, "economics_at": stale_at}
        )
    else:
        repository.markets[candidate.condition_id] = candidate.model_copy(
            update={"reward_max_spread": None}
        )
    await runtime.tick(now=fixed_now + timedelta(seconds=4))

    buys = [
        order for order in repository.managed_orders.values() if order.intent.side is OrderSide.BUY
    ]
    assert len(buys) == 2
    assert all(order.status.value == "CANCELLED" for order in buys)


@pytest.mark.asyncio
async def test_one_leg_partial_fill_cancels_pair_then_offsets_only_filled_inventory(
    fixed_now: datetime,
) -> None:
    candidate = make_candidate(fixed_now)
    snapshot = make_snapshot(fixed_now, candidate)
    scanner = BookScanner(snapshot)
    repository, runtime, _, _ = await _running_runtime(
        fixed_now,
        candidate=candidate,
        scanner=scanner,
    )
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    scanner.books[candidate.token_ids[0]] = PublicBookSnapshot(
        token_id=candidate.token_ids[0],
        generation="one-leg-fill",
        observed_at=fixed_now + timedelta(seconds=3),
        best_bid=Decimal("0.48"),
        best_ask=Decimal("0.49"),
        bid_quantity=Decimal("4"),
        ask_quantity=Decimal("4"),
    )
    scanner.books[candidate.token_ids[1]] = PublicBookSnapshot(
        token_id=candidate.token_ids[1],
        generation="other-leg-rests",
        observed_at=fixed_now + timedelta(seconds=3),
        best_bid=Decimal("0.48"),
        best_ask=Decimal("0.99"),
        bid_quantity=Decimal("4"),
        ask_quantity=Decimal("4"),
    )

    await runtime.tick(now=fixed_now + timedelta(seconds=4))
    buys = [
        order for order in repository.managed_orders.values() if order.intent.side is OrderSide.BUY
    ]
    assert len(repository.shadow_fills) == 1
    assert all(order.status.value == "CANCELLED" for order in buys)
    assert {order.filled_quantity for order in buys} == {Decimal("0"), Decimal("4")}

    await runtime.tick(now=fixed_now + timedelta(seconds=5))
    recovery_sells = [
        order
        for order in repository.managed_orders.values()
        if order.reason == "INVENTORY_RECOVERY_OFFSET" and order.status.value == "LIVE"
    ]
    assert len(recovery_sells) == 1
    assert recovery_sells[0].intent.token_id == candidate.token_ids[0]
    assert recovery_sells[0].intent.quantity == Decimal("4")


@pytest.mark.asyncio
async def test_same_tick_crossing_buy_pair_applies_at_most_one_fill(
    fixed_now: datetime,
) -> None:
    candidate = make_candidate(fixed_now)
    snapshot = make_snapshot(fixed_now, candidate)
    scanner = BookScanner(snapshot)
    repository, runtime, _, _ = await _running_runtime(
        fixed_now,
        candidate=candidate,
        scanner=scanner,
    )
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    scanner.set_books(
        generation="both-buy-legs-cross",
        observed_at=fixed_now + timedelta(seconds=3),
        ask="0.49",
        bid="0.48",
        quantity="100",
    )

    await runtime.tick(now=fixed_now + timedelta(seconds=4))

    buys = [
        order for order in repository.managed_orders.values() if order.intent.side is OrderSide.BUY
    ]
    positioned_tokens = {
        item["token_id"] for item in repository.positions if Decimal(str(item["quantity"])) > 0
    }
    assert len(repository.shadow_fills) == 1
    assert len(positioned_tokens) == 1
    assert {order.status for order in buys} == {OrderStatus.FILLED, OrderStatus.CANCELLED}
    assert not any(order.status in {OrderStatus.LIVE, OrderStatus.PARTIAL} for order in buys)


@pytest.mark.asyncio
async def test_runtime_book_polling_respects_per_token_interval(
    fixed_now: datetime,
) -> None:
    candidate = make_candidate(fixed_now)
    snapshot = make_snapshot(fixed_now, candidate)
    scanner = BookScanner(snapshot)
    repository, runtime, _, _ = await _running_runtime(
        fixed_now,
        candidate=candidate,
        scanner=scanner,
    )
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    scanner.set_books(
        generation="resting-1",
        observed_at=fixed_now + timedelta(seconds=3),
        ask="0.99",
    )

    await runtime.tick(now=fixed_now + timedelta(seconds=4))
    assert sum(scanner.book_calls.values()) == 2

    scanner.set_books(
        generation="resting-2",
        observed_at=fixed_now + timedelta(seconds=5),
        ask="0.99",
    )
    await runtime.tick(now=fixed_now + timedelta(seconds=6))
    assert sum(scanner.book_calls.values()) == 2

    scanner.set_books(
        generation="resting-3",
        observed_at=fixed_now + timedelta(seconds=8),
        ask="0.99",
    )
    await runtime.tick(now=fixed_now + timedelta(seconds=9))
    assert sum(scanner.book_calls.values()) == 4
    assert repository.shadow_fills == []


@pytest.mark.asyncio
async def test_runtime_book_polling_deduplicates_and_runs_with_bounded_concurrency(
    fixed_now: datetime,
) -> None:
    candidate = make_candidate(fixed_now)
    snapshot = make_snapshot(fixed_now, candidate)
    scanner = BlockingBookScanner(snapshot)
    _, runtime, _, _ = await _running_runtime(
        fixed_now,
        candidate=candidate,
        scanner=scanner,
        runtime_settings=Settings(
            env=Environment.TEST,
            agent_enabled=False,
            shadow_execution_enabled=True,
            shadow_geo_allowed=True,
            book_poll_concurrency=2,
            book_poll_batch_timeout_seconds=2,
        ),
    )
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    scanner.set_books(
        generation="bounded-concurrency",
        observed_at=fixed_now + timedelta(seconds=3),
        ask="0.99",
    )

    tick = asyncio.create_task(runtime.tick(now=fixed_now + timedelta(seconds=4)))
    await asyncio.wait_for(scanner.concurrent_books.wait(), timeout=1)
    assert scanner.max_active_book_calls == 2
    assert scanner.book_calls == {token_id: 1 for token_id in candidate.token_ids}
    scanner.release_books.set()
    await tick


@pytest.mark.asyncio
async def test_runtime_book_batch_timeout_is_bounded_and_does_not_retry_in_same_tick(
    fixed_now: datetime,
) -> None:
    candidate = make_candidate(fixed_now)
    snapshot = make_snapshot(fixed_now, candidate)
    scanner = BlockingBookScanner(snapshot)
    repository, runtime, _, _ = await _running_runtime(
        fixed_now,
        candidate=candidate,
        scanner=scanner,
        runtime_settings=Settings(
            env=Environment.TEST,
            agent_enabled=False,
            shadow_execution_enabled=True,
            shadow_geo_allowed=True,
            book_poll_concurrency=2,
            book_poll_batch_timeout_seconds=1,
        ),
    )
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    scanner.set_books(
        generation="will-time-out",
        observed_at=fixed_now + timedelta(seconds=3),
        ask="0.49",
    )

    loop = asyncio.get_running_loop()
    started = loop.time()
    await runtime.tick(now=fixed_now + timedelta(seconds=4))
    elapsed = loop.time() - started

    assert elapsed < 2
    assert scanner.book_calls == {token_id: 1 for token_id in candidate.token_ids}
    assert scanner.cancelled_book_calls == 2
    assert repository.shadow_fills == []
    assert repository.positions == []


@pytest.mark.asyncio
async def test_due_book_refresh_timeout_never_fills_from_previous_cached_book(
    fixed_now: datetime,
) -> None:
    candidate = make_candidate(fixed_now)
    snapshot = make_snapshot(fixed_now, candidate)
    scanner = BlockingBookScanner(snapshot)
    scanner.release_books.set()
    repository, runtime, _, _ = await _running_runtime(
        fixed_now,
        candidate=candidate,
        scanner=scanner,
        runtime_settings=Settings(
            env=Environment.TEST,
            agent_enabled=False,
            shadow_execution_enabled=True,
            shadow_geo_allowed=True,
            book_poll_interval_seconds=5,
            book_poll_concurrency=2,
            book_poll_batch_timeout_seconds=1,
        ),
    )
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    # The first response is crossing but timestamped one second after tick start, so it cannot be
    # consumed in that tick. At the next due tick it would look four seconds old and fill if a
    # timed-out refresh were allowed to fall back to this cache entry.
    scanner.set_books(
        generation="cached-crossing",
        observed_at=fixed_now + timedelta(seconds=5),
        ask="0.49",
        quantity="100",
    )
    await runtime.tick(now=fixed_now + timedelta(seconds=4))
    assert repository.shadow_fills == []

    scanner.release_books.clear()
    await runtime.tick(now=fixed_now + timedelta(seconds=9))

    assert scanner.cancelled_book_calls == 2
    assert repository.shadow_fills == []
    assert repository.positions == []


@pytest.mark.asyncio
async def test_slow_book_batch_writer_takeover_blocks_every_post_io_mutation(
    fixed_now: datetime,
) -> None:
    wall_clock = {"now": fixed_now}
    repository = InMemoryRepository(clock=lambda: wall_clock["now"])
    candidate = make_candidate(fixed_now)
    snapshot = make_snapshot(fixed_now, candidate)
    scanner = BlockingBookScanner(snapshot)
    repository, runtime, _, _ = await _running_runtime(
        fixed_now,
        candidate=candidate,
        repository=repository,
        scanner=scanner,
        runtime_settings=Settings(
            env=Environment.TEST,
            agent_enabled=False,
            shadow_execution_enabled=True,
            shadow_geo_allowed=True,
            book_poll_concurrency=2,
            book_poll_batch_timeout_seconds=8,
            writer_lease_seconds=30,
        ),
    )
    wall_clock["now"] = fixed_now + timedelta(seconds=2)
    await runtime.tick(now=wall_clock["now"])
    scanner.set_books(
        generation="cross-after-takeover",
        observed_at=fixed_now + timedelta(seconds=3),
        ask="0.49",
        quantity="100",
    )
    before_orders = dict(repository.managed_orders)
    before_accounting = dict(repository.accounting_snapshot or {})
    before_outbox = list(repository.outbox)

    wall_clock["now"] = fixed_now + timedelta(seconds=4)
    old_writer_tick = asyncio.create_task(runtime.tick(now=wall_clock["now"]))
    await asyncio.wait_for(scanner.concurrent_books.wait(), timeout=1)
    wall_clock["now"] = fixed_now + timedelta(seconds=40)
    takeover_fence = await repository.acquire_writer_lease(
        lease_name="runtime-writer",
        holder_id="runtime-two",
        now=wall_clock["now"],
        lease_seconds=30,
    )
    assert takeover_fence == 2
    scanner.release_books.set()

    with pytest.raises(RuntimeError, match="RUNTIME_WRITER_FENCE_LOST"):
        await old_writer_tick
    assert repository.managed_orders == before_orders
    assert repository.accounting_snapshot == before_accounting
    assert repository.outbox == before_outbox
    assert repository.shadow_fills == []
    assert repository.positions == []


@pytest.mark.asyncio
async def test_shadow_fill_uses_all_crossing_book_levels(fixed_now: datetime) -> None:
    candidate = make_candidate(fixed_now)
    snapshot = make_snapshot(fixed_now, candidate)
    scanner = BookScanner(snapshot)
    repository, runtime, _, _ = await _running_runtime(
        fixed_now,
        candidate=candidate,
        scanner=scanner,
    )
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    token_id = candidate.token_ids[0]
    scanner.books[token_id] = PublicBookSnapshot(
        token_id=token_id,
        generation="multi-level-fill",
        observed_at=fixed_now + timedelta(seconds=3),
        best_bid=Decimal("0.47"),
        best_ask=Decimal("0.48"),
        bid_quantity=Decimal("10"),
        ask_quantity=Decimal("2"),
        tick_size=Decimal("0.01"),
        bid_levels=((Decimal("0.47"), Decimal("10")),),
        ask_levels=(
            (Decimal("0.48"), Decimal("2")),
            (Decimal("0.49"), Decimal("3")),
            (Decimal("0.50"), Decimal("100")),
        ),
    )
    other_token = candidate.token_ids[1]
    scanner.books[other_token] = PublicBookSnapshot(
        token_id=other_token,
        generation="other-rests",
        observed_at=fixed_now + timedelta(seconds=3),
        best_bid=Decimal("0.48"),
        best_ask=Decimal("0.99"),
        bid_quantity=Decimal("10"),
        ask_quantity=Decimal("10"),
        tick_size=Decimal("0.01"),
    )

    await runtime.tick(now=fixed_now + timedelta(seconds=4))

    filled = next(
        order for order in repository.managed_orders.values() if order.intent.token_id == token_id
    )
    assert filled.filled_quantity == Decimal("5")


@pytest.mark.asyncio
async def test_recovery_sell_rejection_retries_missing_leg_without_duplicate_sell(
    fixed_now: datetime,
) -> None:
    repository = FailingSingleSubmitRepository(fail_call=2)
    candidate = make_candidate(fixed_now)
    repository.positions = [
        {
            "condition_id": candidate.condition_id,
            "token_id": token_id,
            "quantity": Decimal("4"),
            "average_cost_pusd": Decimal("0.49"),
            "generation": 0,
            "observed_at": fixed_now,
        }
        for token_id in candidate.token_ids
    ]
    repository, runtime, _, _ = await _running_runtime(
        fixed_now,
        candidate=candidate,
        repository=repository,
    )
    await runtime.tick(now=fixed_now + timedelta(seconds=2))
    assert (
        len(
            [
                order
                for order in repository.managed_orders.values()
                if order.intent.side is OrderSide.SELL and order.status.value == "LIVE"
            ]
        )
        == 1
    )
    assert not any(
        order.intent.side is OrderSide.BUY for order in repository.managed_orders.values()
    )

    # The submit failure marks this heartbeat unhealthy. The next tick retires the one committed
    # recovery SELL; only a later healthy tick may rebuild both position-backed offsets.
    await runtime.tick(now=fixed_now + timedelta(seconds=4))
    assert not any(
        order.intent.side is OrderSide.SELL and order.status.value == "LIVE"
        for order in repository.managed_orders.values()
    )

    await runtime.tick(now=fixed_now + timedelta(seconds=6))
    live_sells = [
        order
        for order in repository.managed_orders.values()
        if order.intent.side is OrderSide.SELL and order.status.value == "LIVE"
    ]
    assert len(live_sells) == 2
    assert {order.intent.token_id for order in live_sells} == set(candidate.token_ids)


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
            book_poll_interval_seconds=1,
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
    assert len(repository.shadow_fills) == 1
    assert all(
        order.status.value == "CANCELLED"
        for order in repository.managed_orders.values()
        if order.intent.side is OrderSide.BUY
    )
    assert sum((Decimal(str(item["quantity"])) for item in repository.positions), Decimal("0")) == 4
    assert repository.accounting_snapshot["cash_pusd"] == Decimal("198.04")
    assert repository.loss_reservations == {}

    # Recreating RuntimeService simulates a process restart. The durable generation ledger
    # still prevents the same book liquidity from being consumed twice.
    restarted = RuntimeService(
        repository=repository,
        scanner=scanner,
        settings=Settings(
            env=Environment.TEST,
            shadow_execution_enabled=True,
            shadow_geo_allowed=True,
            book_poll_interval_seconds=1,
        ),
        public_key=private.public_key(),
        holder_id="runtime-one",
    )
    await restarted.acquire(now=fixed_now + timedelta(seconds=6))
    await restarted.tick(now=fixed_now + timedelta(seconds=7))
    # A new writer epoch first establishes its own heartbeat; deterministic mutations resume on
    # the following tick, after that liveness boundary is durable.
    await restarted.tick(now=fixed_now + timedelta(seconds=8))
    assert len(repository.shadow_fills) == 1
    recovery_orders = [
        order
        for order in repository.managed_orders.values()
        if order.reason == "INVENTORY_RECOVERY_OFFSET"
    ]
    assert len(recovery_orders) == 1
    assert all(order.intent.side is OrderSide.SELL for order in recovery_orders)
    assert {order.intent.quantity for order in recovery_orders} == {Decimal("4")}

    scanner.set_books(
        generation="g2",
        observed_at=fixed_now + timedelta(seconds=8, microseconds=1),
        ask="0.99",
        bid="0.51",
        quantity="100",
    )
    await restarted.tick(now=fixed_now + timedelta(seconds=9))
    assert len(repository.shadow_fills) == 2
    assert all(
        repository.managed_orders[order.local_order_id].status.value == "FILLED"
        for order in recovery_orders
    )
    assert all(Decimal(str(item["quantity"])) == 0 for item in repository.positions)
    assert repository.accounting_snapshot["cash_pusd"] == Decimal("200.08")
    assert {
        fill.filled_at
        for fill in repository.shadow_fills
        if fill.shadow_order_id
        in {
            repository.shadow_orders[order.platform_order_id].shadow_order_id
            for order in recovery_orders
        }
    } == {fixed_now + timedelta(seconds=8, microseconds=1)}
    replacement_buys = [
        order
        for order in repository.managed_orders.values()
        if order.intent.side is OrderSide.BUY and order.status.value == "LIVE"
    ]
    assert replacement_buys == []

    # A recovery fill that made both tokens flat cannot rebuild in the same reconcile call.
    await restarted.tick(now=fixed_now + timedelta(seconds=10))
    replacement_buys = [
        order
        for order in repository.managed_orders.values()
        if order.intent.side is OrderSide.BUY and order.status.value == "LIVE"
    ]
    assert len(replacement_buys) == 2
    assert {order.intent.quantity for order in replacement_buys} == {Decimal("50")}

    # A second fill cycle switches to position-backed maker offsets; it never compounds
    # inventory by restoring another BUY pair while positions remain non-zero.
    scanner.set_books(
        generation="g3",
        observed_at=fixed_now + timedelta(seconds=11),
        ask="0.49",
        bid="0.48",
        quantity="100",
    )
    await restarted.tick(now=fixed_now + timedelta(seconds=12))
    assert len(repository.shadow_fills) == 3
    assert not any(
        order.intent.side is OrderSide.BUY and order.status.value in {"LIVE", "PARTIAL"}
        for order in repository.managed_orders.values()
    )
    second_recovery = [
        order
        for order in repository.managed_orders.values()
        if order.reason == "INVENTORY_RECOVERY_OFFSET" and order.status.value == "LIVE"
    ]
    assert len(second_recovery) == 1
    assert {order.intent.quantity for order in second_recovery} == {Decimal("50")}

    # CLOSE_ONLY creates position-backed SELLs only, then transitions to STOPPED when flat.
    repository.strategies["strategy-1"] = repository.strategies["strategy-1"].model_copy(
        update={"lifecycle": Lifecycle.CLOSE_ONLY}
    )
    scanner.set_books(
        generation="g4",
        observed_at=fixed_now + timedelta(seconds=13),
        ask="0.52",
        bid="0.50",
        quantity="100",
    )
    await restarted.tick(now=fixed_now + timedelta(seconds=14))
    assert all(
        repository.managed_orders[order.local_order_id].status.value == "FILLED"
        for order in second_recovery
    )
    assert all(Decimal(str(item["quantity"])) == 0 for item in repository.positions)
    assert repository.strategies["strategy-1"].lifecycle is Lifecycle.STOPPED
    assert repository.strategies["strategy-1"].stopped_at == fixed_now + timedelta(seconds=14)
    assert repository.accounting_snapshot["cash_pusd"] == Decimal("200.08")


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
