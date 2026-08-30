from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from agent_poly.adapters.polymarket_public import PublicBookSnapshot
from agent_poly.domain.enums import Lifecycle, OrderSide, OrderStatus
from agent_poly.domain.models import ManagedOrder, OrderIntent, SnapshotGenerations
from agent_poly.persistence.postgres import PostgresRepository
from agent_poly.runtime.shadow import ShadowExecutionPort, ShadowOrder
from tests.conftest import make_candidate, make_snapshot

POSTGRES_URL = os.environ.get("AGENT_POLY_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not POSTGRES_URL, reason="AGENT_POLY_TEST_DATABASE_URL is not set"),
]


@pytest.mark.asyncio
async def test_postgres_shadow_fill_is_fenced_atomic_and_generation_idempotent(
    fixed_now,
) -> None:
    assert POSTGRES_URL is not None
    repository = await PostgresRepository.connect(POSTGRES_URL)
    try:
        await repository.apply_migrations(Path("migrations"))
        await repository._pool.execute(
            """TRUNCATE shadow.fills,shadow.orders,agent_poly.outbox,
               agent_poly.runtime_book_generations,agent_poly.loss_budget_reservations,
               agent_poly.orders,agent_poly.positions,agent_poly.strategies,
               agent_poly.accounting_snapshots,agent_poly.writer_leases
               RESTART IDENTITY CASCADE"""
        )
        await repository._pool.execute(
            """UPDATE agent_poly.runtime_state SET writer_fence=0,
               positions_generation=0,open_orders_generation=0,cash_generation=0,
               account_state='HEALTHY',heartbeat_at=NULL,started_at=NULL,last_error=NULL
               WHERE singleton"""
        )
        await repository._pool.execute(
            """UPDATE agent_poly.kill_switch SET engaged=false,revision=0,
               reason=NULL,actor=NULL WHERE singleton"""
        )
        database_now = await repository._pool.fetchval("SELECT clock_timestamp()")
        fence = await repository.acquire_writer_lease(
            lease_name="runtime-writer",
            holder_id="postgres-test",
            now=database_now,
            lease_seconds=30,
        )
        assert fence is not None
        assert await repository.heartbeat_runtime(
            holder_id="postgres-test",
            fence_token=fence,
            now=database_now,
            last_error=None,
        )
        claim_key = f"postgres-provider-claim-{uuid4()}"
        claim_expiry = fixed_now + timedelta(days=365)
        assert await repository.pin_idempotent_request(
            scope="postgres-provider-claim",
            key=claim_key,
            request_sha256="a" * 64,
            expires_at=claim_expiry,
        )
        assert await repository.pin_idempotent_request(
            scope="postgres-provider-claim",
            key=claim_key,
            request_sha256="a" * 64,
            expires_at=claim_expiry,
        )
        assert not await repository.pin_idempotent_request(
            scope="postgres-provider-claim",
            key=claim_key,
            request_sha256="b" * 64,
            expires_at=claim_expiry,
        )
        claim = await repository._pool.fetchrow(
            """SELECT request_sha256,response_status,response_body
               FROM agent_poly.idempotency_keys
               WHERE scope=$1 AND idempotency_key=$2""",
            "postgres-provider-claim",
            claim_key,
        )
        assert dict(claim) == {
            "request_sha256": "a" * 64,
            "response_status": 102,
            "response_body": {"state": "CLAIMED"},
        }
        candidate = make_candidate(fixed_now, condition_id="postgres-shadow")
        frozen = make_snapshot(fixed_now, candidate)
        await repository.replace_markets(snapshot=frozen, writer_fence=fence)
        latest = await repository.get_latest_snapshot()
        assert latest is not None
        assert latest.snapshot_id == frozen.snapshot_id
        assert latest.sha256() == frozen.sha256()
        job, created = await repository.create_agent_job(
            snapshot=latest,
            requested_by="postgres-integration",
            idempotency_key="postgres-first-agent-job",
            now=fixed_now,
            max_jobs_since=fixed_now - timedelta(hours=24),
            max_jobs=12,
        )
        assert created is True and job.status.value == "QUEUED"
        stored_market = (await repository.list_markets(limit=1))[0]
        assert stored_market.token_midpoints == (
            Decimal("0.50"),
            Decimal("0.50"),
        )
        assert stored_market.reward_min_size == candidate.reward_min_size
        assert stored_market.reward_max_spread == Decimal("0.03")
        strategy_id = uuid4()
        await repository._pool.execute(
            """INSERT INTO agent_poly.strategies(
               strategy_id,condition_id,owner,lifecycle,allocated_capital_pusd,
               expected_daily_pusd,created_at,updated_at)
               VALUES($1,$2,'AGENT','RUNNING',50,5,$3,$3)""",
            strategy_id,
            candidate.condition_id,
            fixed_now,
        )
        await repository.initialize_shadow_accounting(
            initial_cash_pusd=Decimal("200"),
            now=database_now,
            writer_fence=fence,
        )
        kill_switch = await repository.get_kill_switch()
        assert kill_switch.engaged is False and kill_switch.revision == 0
        intent = OrderIntent(
            intent_id=str(uuid4()),
            strategy_id=str(strategy_id),
            condition_id=candidate.condition_id,
            token_id=candidate.token_ids[0],
            side=OrderSide.BUY,
            price=Decimal("0.50"),
            quantity=Decimal("10"),
            max_loss_pusd=Decimal("5"),
            lifecycle=Lifecycle.RUNNING,
            generations=SnapshotGenerations(positions=0, open_orders=0, cash=0),
            created_at=fixed_now,
        )
        port = ShadowExecutionPort(store=repository)
        local_order_id = str(uuid4())
        platform_order_id = f"shadow-{local_order_id}"
        managed = ManagedOrder(
            local_order_id=local_order_id,
            intent=intent,
            status=OrderStatus.LIVE,
            platform_order_id=platform_order_id,
            reservation_pusd=intent.max_loss_pusd,
            updated_at=fixed_now,
        )
        shadow = ShadowOrder(
            shadow_order_id=f"shadow-order-{local_order_id}",
            platform_order_id=platform_order_id,
            intent=intent,
            remaining_quantity=intent.quantity,
            state="LIVE",
            created_at=fixed_now,
            updated_at=fixed_now,
        )
        sibling_intent = intent.model_copy(
            update={
                "intent_id": str(uuid4()),
                "token_id": candidate.token_ids[1],
            }
        )
        sibling_local_order_id = str(uuid4())
        sibling_platform_order_id = f"shadow-{sibling_local_order_id}"
        sibling_managed = ManagedOrder(
            local_order_id=sibling_local_order_id,
            intent=sibling_intent,
            status=OrderStatus.LIVE,
            platform_order_id=sibling_platform_order_id,
            reservation_pusd=sibling_intent.max_loss_pusd,
            updated_at=fixed_now,
        )
        sibling_shadow = ShadowOrder(
            shadow_order_id=f"shadow-order-{sibling_local_order_id}",
            platform_order_id=sibling_platform_order_id,
            intent=sibling_intent,
            remaining_quantity=sibling_intent.quantity,
            state="LIVE",
            created_at=fixed_now,
            updated_at=fixed_now,
        )
        with pytest.raises(RuntimeError, match="SHADOW_BUY_PAIR_REQUIRED"):
            await repository.commit_shadow_submit(
                order=managed,
                shadow_order=shadow,
                now=database_now,
                writer_fence=fence,
            )
        assert await repository.commit_shadow_submit_pair(
            orders=(managed, sibling_managed),
            shadow_orders=(shadow, sibling_shadow),
            now=database_now,
            writer_fence=fence,
        ) == (managed, sibling_managed)
        exact_state = await repository._pool.fetchrow(
            """SELECT
                 (SELECT count(*) FROM agent_poly.orders) AS managed,
                 (SELECT count(*) FROM shadow.orders) AS shadow,
                 (SELECT count(*) FROM agent_poly.loss_budget_reservations) AS reservations,
                 (SELECT count(*) FROM agent_poly.outbox) AS outbox,
                 (SELECT open_orders_generation FROM agent_poly.runtime_state
                  WHERE singleton) AS open_generation"""
        )
        assert await repository.commit_shadow_submit_pair(
            orders=(managed, sibling_managed),
            shadow_orders=(shadow, sibling_shadow),
            now=database_now,
            writer_fence=fence,
        ) == (managed, sibling_managed)
        assert dict(
            await repository._pool.fetchrow(
                """SELECT
                     (SELECT count(*) FROM agent_poly.orders) AS managed,
                     (SELECT count(*) FROM shadow.orders) AS shadow,
                     (SELECT count(*) FROM agent_poly.loss_budget_reservations) AS reservations,
                     (SELECT count(*) FROM agent_poly.outbox) AS outbox,
                     (SELECT open_orders_generation FROM agent_poly.runtime_state
                      WHERE singleton) AS open_generation"""
            )
        ) == dict(exact_state)
        mapping = await repository._pool.fetchrow(
            """SELECT local_order_id,intent_id
               FROM shadow.orders WHERE shadow_order_id=$1""",
            shadow.shadow_order_id,
        )
        assert dict(mapping) == {
            "local_order_id": UUID(managed.local_order_id),
            "intent_id": UUID(intent.intent_id),
        }

        async def apply(generation: str, quantity: str, second: int, writer_fence: int):
            by_local = {
                current.local_order_id: current
                for current in await repository.list_managed_orders()
            }
            current = by_local[managed.local_order_id]
            current_sibling = by_local[sibling_managed.local_order_id]
            observed_at = fixed_now + timedelta(seconds=second)
            book = PublicBookSnapshot(
                token_id=intent.token_id,
                generation=generation,
                observed_at=observed_at,
                best_bid=Decimal("0.48"),
                best_ask=Decimal("0.49"),
                bid_quantity=Decimal(quantity),
                ask_quantity=Decimal(quantity),
            )
            fill = await port.simulate_cross(
                platform_order_id=current.platform_order_id,
                observed_price=book.best_ask,
                available_quantity=Decimal(quantity),
                observed_at=observed_at,
                persist=False,
            )
            assert fill is not None
            current_sibling_shadow = await repository.get_shadow_order_by_platform_id(
                current_sibling.platform_order_id
            )
            assert current_sibling_shadow is not None
            cancelled_sibling = current_sibling.model_copy(
                update={
                    "status": OrderStatus.CANCELLED,
                    "reservation_pusd": Decimal("0"),
                    "reason": "SIBLING_BUY_FILL_LIQUIDITY_RETIRED",
                    "updated_at": observed_at,
                }
            )
            cancelled_sibling_shadow = replace(
                current_sibling_shadow,
                state="CANCELLED",
                updated_at=observed_at,
            )
            updated = await repository.apply_shadow_fill(
                order=current,
                fill=fill,
                book=book,
                now=observed_at,
                writer_fence=writer_fence,
                sibling_cancellations=((cancelled_sibling, cancelled_sibling_shadow),),
            )
            return updated, fill, book, current

        partial, first_fill, first_book, original = await apply("generation-1", "4", 1, fence)
        assert partial is not None and partial.status is OrderStatus.CANCELLED
        assert (
            await repository.apply_shadow_fill(
                order=original,
                fill=first_fill,
                book=first_book,
                now=first_book.observed_at,
                writer_fence=fence,
            )
            is None
        )
        before = await repository._pool.fetchrow(
            """SELECT (SELECT count(*) FROM shadow.fills) AS fills,
               (SELECT count(*) FROM agent_poly.outbox) AS outbox,
               (SELECT quantity FROM agent_poly.positions LIMIT 1) AS quantity"""
        )
        bad_book = replace(first_book, generation="bad-fence")
        bad_fill = replace(
            first_fill,
            fill_id=f"{first_fill.fill_id}-bad-fence",
        )
        with pytest.raises(RuntimeError, match="RUNTIME_WRITER_FENCE_LOST"):
            await repository.apply_shadow_fill(
                order=original,
                fill=bad_fill,
                book=bad_book,
                now=bad_book.observed_at,
                writer_fence=fence + 1,
            )
        after = await repository._pool.fetchrow(
            """SELECT (SELECT count(*) FROM shadow.fills) AS fills,
               (SELECT count(*) FROM agent_poly.outbox) AS outbox,
               (SELECT quantity FROM agent_poly.positions LIMIT 1) AS quantity"""
        )
        assert dict(after) == dict(before)

        order = await repository._pool.fetchrow(
            """SELECT status,filled_quantity,reserved_loss_pusd
               FROM agent_poly.orders WHERE intent_id=$1""",
            UUID(intent.intent_id),
        )
        reservation = await repository._pool.fetchrow(
            """SELECT state,amount_pusd FROM agent_poly.loss_budget_reservations
               WHERE intent_id=$1""",
            UUID(intent.intent_id),
        )
        accounting = await repository._pool.fetchrow(
            """SELECT cash_pusd,equity_pusd,total_exposure_pusd
               FROM agent_poly.accounting_snapshots ORDER BY captured_at DESC LIMIT 1"""
        )
        assert dict(order) == {
            "status": "CANCELLED",
            "filled_quantity": Decimal("4"),
            "reserved_loss_pusd": Decimal("0"),
        }
        assert dict(reservation) == {"state": "RELEASED", "amount_pusd": Decimal("3")}
        assert dict(accounting) == {
            "cash_pusd": Decimal("198"),
            "equity_pusd": Decimal("200"),
            "total_exposure_pusd": Decimal("2"),
        }
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_postgres_shadow_pair_submit_and_cancel_are_atomic(fixed_now) -> None:
    assert POSTGRES_URL is not None
    repository = await PostgresRepository.connect(POSTGRES_URL)
    try:
        await repository.apply_migrations(Path("migrations"))
        await repository._pool.execute(
            """TRUNCATE shadow.fills,shadow.orders,agent_poly.outbox,
               agent_poly.runtime_book_generations,agent_poly.loss_budget_reservations,
               agent_poly.orders,agent_poly.positions,agent_poly.strategies,
               agent_poly.accounting_snapshots,agent_poly.writer_leases
               RESTART IDENTITY CASCADE"""
        )
        await repository._pool.execute(
            """UPDATE agent_poly.runtime_state SET writer_fence=0,
               account_state='HEALTHY',positions_generation=0,open_orders_generation=0,
               cash_generation=0,heartbeat_at=NULL,started_at=NULL,last_error=NULL
               WHERE singleton"""
        )
        await repository._pool.execute(
            """UPDATE agent_poly.kill_switch SET engaged=false,revision=0,
               reason=NULL,actor=NULL WHERE singleton"""
        )
        database_now = await repository._pool.fetchval("SELECT clock_timestamp()")
        fence = await repository.acquire_writer_lease(
            lease_name="runtime-writer",
            holder_id="postgres-pair-test",
            now=database_now,
            lease_seconds=30,
        )
        assert fence is not None
        assert await repository.heartbeat_runtime(
            holder_id="postgres-pair-test",
            fence_token=fence,
            now=database_now,
            last_error=None,
        )
        candidate = make_candidate(fixed_now, condition_id="postgres-shadow-pair")
        await repository.replace_markets(
            snapshot=make_snapshot(fixed_now, candidate),
            writer_fence=fence,
        )
        strategy_id = uuid4()
        await repository._pool.execute(
            """INSERT INTO agent_poly.strategies(
               strategy_id,condition_id,owner,lifecycle,allocated_capital_pusd,
               expected_daily_pusd,created_at,updated_at)
               VALUES($1,$2,'AGENT','RUNNING',50,5,$3,$3)""",
            strategy_id,
            candidate.condition_id,
            fixed_now,
        )
        await repository.initialize_shadow_accounting(
            initial_cash_pusd=Decimal("200"),
            now=database_now,
            writer_fence=fence,
        )

        def pair_leg(token_id: str) -> tuple[ManagedOrder, ShadowOrder]:
            intent = OrderIntent(
                intent_id=str(uuid4()),
                strategy_id=str(strategy_id),
                condition_id=candidate.condition_id,
                token_id=token_id,
                side=OrderSide.BUY,
                price=Decimal("0.50"),
                quantity=Decimal("10"),
                max_loss_pusd=Decimal("5"),
                lifecycle=Lifecycle.RUNNING,
                generations=SnapshotGenerations(positions=0, open_orders=0, cash=0),
                created_at=fixed_now,
            )
            local_order_id = str(uuid4())
            platform_order_id = f"shadow-{local_order_id}"
            managed = ManagedOrder(
                local_order_id=local_order_id,
                intent=intent,
                status=OrderStatus.LIVE,
                platform_order_id=platform_order_id,
                reservation_pusd=intent.max_loss_pusd,
                updated_at=fixed_now,
            )
            return managed, ShadowOrder(
                shadow_order_id=f"shadow-order-{local_order_id}",
                platform_order_id=platform_order_id,
                intent=intent,
                remaining_quantity=intent.quantity,
                state="LIVE",
                created_at=fixed_now,
                updated_at=fixed_now,
            )

        yes = pair_leg(candidate.token_ids[0])
        no = pair_leg(candidate.token_ids[1])
        empty_aggregate = await repository._pool.fetchrow(
            """SELECT
                 (SELECT count(*) FROM agent_poly.orders) AS managed,
                 (SELECT count(*) FROM shadow.orders) AS shadow,
                 (SELECT count(*) FROM agent_poly.loss_budget_reservations) AS reservations,
                 (SELECT count(*) FROM agent_poly.outbox) AS outbox,
                 (SELECT open_orders_generation FROM agent_poly.runtime_state
                  WHERE singleton) AS open_generation"""
        )
        await repository._pool.execute(
            "UPDATE agent_poly.kill_switch SET engaged=true WHERE singleton"
        )
        with pytest.raises(RuntimeError, match="SHADOW_SUBMIT_KILL_SWITCH_ENGAGED"):
            await repository.commit_shadow_submit_pair(
                orders=(yes[0], no[0]),
                shadow_orders=(yes[1], no[1]),
                now=database_now,
                writer_fence=fence,
            )
        assert dict(
            await repository._pool.fetchrow(
                """SELECT
                     (SELECT count(*) FROM agent_poly.orders) AS managed,
                     (SELECT count(*) FROM shadow.orders) AS shadow,
                     (SELECT count(*) FROM agent_poly.loss_budget_reservations) AS reservations,
                     (SELECT count(*) FROM agent_poly.outbox) AS outbox,
                     (SELECT open_orders_generation FROM agent_poly.runtime_state
                      WHERE singleton) AS open_generation"""
            )
        ) == dict(empty_aggregate)
        await repository._pool.execute(
            "UPDATE agent_poly.kill_switch SET engaged=false WHERE singleton"
        )
        await repository._pool.execute(
            "UPDATE agent_poly.strategies SET lifecycle='PAUSED' WHERE strategy_id=$1",
            strategy_id,
        )
        with pytest.raises(RuntimeError, match="SHADOW_SUBMIT_STRATEGY_NOT_RUNNING"):
            await repository.commit_shadow_submit_pair(
                orders=(yes[0], no[0]),
                shadow_orders=(yes[1], no[1]),
                now=database_now,
                writer_fence=fence,
            )
        assert dict(
            await repository._pool.fetchrow(
                """SELECT
                     (SELECT count(*) FROM agent_poly.orders) AS managed,
                     (SELECT count(*) FROM shadow.orders) AS shadow,
                     (SELECT count(*) FROM agent_poly.loss_budget_reservations) AS reservations,
                     (SELECT count(*) FROM agent_poly.outbox) AS outbox,
                     (SELECT open_orders_generation FROM agent_poly.runtime_state
                      WHERE singleton) AS open_generation"""
            )
        ) == dict(empty_aggregate)
        await repository._pool.execute(
            "UPDATE agent_poly.strategies SET lifecycle='RUNNING' WHERE strategy_id=$1",
            strategy_id,
        )
        assert await repository.commit_shadow_submit_pair(
            orders=(yes[0], no[0]),
            shadow_orders=(yes[1], no[1]),
            now=database_now,
            writer_fence=fence,
        ) == (yes[0], no[0])
        aggregate = await repository._pool.fetchrow(
            """SELECT
                 (SELECT count(*) FROM agent_poly.orders) AS managed,
                 (SELECT count(*) FROM shadow.orders) AS shadow,
                 (SELECT count(*) FROM agent_poly.loss_budget_reservations
                  WHERE state='RESERVED') AS reservations,
                 (SELECT count(*) FROM agent_poly.outbox) AS outbox,
                 (SELECT open_orders_generation FROM agent_poly.runtime_state
                  WHERE singleton) AS open_generation,
                 (SELECT total_exposure_pusd FROM agent_poly.accounting_snapshots
                  ORDER BY captured_at DESC LIMIT 1) AS exposure"""
        )
        assert dict(aggregate) == {
            "managed": 2,
            "shadow": 2,
            "reservations": 2,
            "outbox": 3,
            "open_generation": 1,
            "exposure": Decimal("10"),
        }

        fill_at = database_now + timedelta(seconds=1)
        fill_book = PublicBookSnapshot(
            token_id=yes[0].intent.token_id,
            generation="pair-first-buy-fill",
            observed_at=fill_at,
            best_bid=Decimal("0.49"),
            best_ask=Decimal("0.50"),
            bid_quantity=Decimal("4"),
            ask_quantity=Decimal("4"),
        )
        pair_fill = await ShadowExecutionPort(store=repository).simulate_cross(
            platform_order_id=yes[0].platform_order_id,
            observed_price=fill_book.best_ask,
            available_quantity=fill_book.ask_quantity,
            observed_at=fill_at,
            persist=False,
        )
        assert pair_fill is not None
        before_missing_sibling = await repository._pool.fetchrow(
            """SELECT
                 (SELECT count(*) FROM shadow.fills) AS fills,
                 (SELECT count(*) FROM agent_poly.runtime_book_generations) AS books,
                 (SELECT count(*) FROM agent_poly.positions) AS positions,
                 (SELECT count(*) FROM agent_poly.outbox) AS outbox,
                 (SELECT open_orders_generation FROM agent_poly.runtime_state
                  WHERE singleton) AS open_generation"""
        )
        tampered = yes[0].model_copy(
            update={"intent": yes[0].intent.model_copy(update={"strategy_id": str(uuid4())})}
        )
        with pytest.raises(RuntimeError, match="SHADOW_MANAGED_ORDER_MAPPING_CONFLICT"):
            await repository.apply_shadow_fill(
                order=tampered,
                fill=pair_fill,
                book=fill_book,
                now=fill_at,
                writer_fence=fence,
            )
        assert dict(
            await repository._pool.fetchrow(
                """SELECT
                     (SELECT count(*) FROM shadow.fills) AS fills,
                     (SELECT count(*) FROM agent_poly.runtime_book_generations) AS books,
                     (SELECT count(*) FROM agent_poly.positions) AS positions,
                     (SELECT count(*) FROM agent_poly.outbox) AS outbox,
                     (SELECT open_orders_generation FROM agent_poly.runtime_state
                      WHERE singleton) AS open_generation"""
            )
        ) == dict(before_missing_sibling)
        with pytest.raises(RuntimeError, match="SHADOW_BUY_SIBLING_SET_INCOMPLETE"):
            await repository.apply_shadow_fill(
                order=yes[0],
                fill=pair_fill,
                book=fill_book,
                now=fill_at,
                writer_fence=fence,
            )
        assert dict(
            await repository._pool.fetchrow(
                """SELECT
                     (SELECT count(*) FROM shadow.fills) AS fills,
                     (SELECT count(*) FROM agent_poly.runtime_book_generations) AS books,
                     (SELECT count(*) FROM agent_poly.positions) AS positions,
                     (SELECT count(*) FROM agent_poly.outbox) AS outbox,
                     (SELECT open_orders_generation FROM agent_poly.runtime_state
                      WHERE singleton) AS open_generation"""
            )
        ) == dict(before_missing_sibling)
        cancelled_sibling = no[0].model_copy(
            update={
                "status": OrderStatus.CANCELLED,
                "reservation_pusd": Decimal("0"),
                "updated_at": fill_at,
                "reason": "SIBLING_BUY_FILL_LIQUIDITY_RETIRED",
            }
        )
        cancelled_sibling_shadow = replace(
            no[1],
            state="CANCELLED",
            updated_at=fill_at,
        )
        filled = await repository.apply_shadow_fill(
            order=yes[0],
            fill=pair_fill,
            book=fill_book,
            now=fill_at,
            writer_fence=fence,
            sibling_cancellations=((cancelled_sibling, cancelled_sibling_shadow),),
        )
        assert filled is not None and filled.status is OrderStatus.CANCELLED
        after_fill = await repository._pool.fetchrow(
            """SELECT
                 (SELECT count(*) FROM agent_poly.loss_budget_reservations
                  WHERE state='RESERVED') AS reservations,
                 (SELECT count(*) FROM agent_poly.outbox) AS outbox,
                 (SELECT open_orders_generation FROM agent_poly.runtime_state
                  WHERE singleton) AS open_generation,
                 (SELECT cash_pusd FROM agent_poly.accounting_snapshots
                  ORDER BY captured_at DESC LIMIT 1) AS cash,
                 (SELECT total_exposure_pusd FROM agent_poly.accounting_snapshots
                  ORDER BY captured_at DESC LIMIT 1) AS exposure"""
        )
        assert dict(after_fill) == {
            "reservations": 0,
            "outbox": 6,
            "open_generation": 2,
            "cash": Decimal("198"),
            "exposure": Decimal("2"),
        }

        # A risk-reducing SELL must not manufacture authoritative PnL evidence when the latest
        # accounting boundary has become UNKNOWN after the BUY liquidity was retired.
        await repository._pool.execute(
            """UPDATE agent_poly.accounting_snapshots SET pnl_known=false
               WHERE snapshot_id=(
                   SELECT snapshot_id FROM agent_poly.accounting_snapshots
                   ORDER BY captured_at DESC,snapshot_id DESC LIMIT 1
               )"""
        )
        generations = await repository.read_runtime_state()
        sell_at = fill_at + timedelta(seconds=1)
        sell_intent = OrderIntent(
            intent_id=str(uuid4()),
            strategy_id=str(strategy_id),
            condition_id=candidate.condition_id,
            token_id=candidate.token_ids[0],
            side=OrderSide.SELL,
            price=Decimal("0.50"),
            quantity=Decimal("2"),
            max_loss_pusd=Decimal("1"),
            lifecycle=Lifecycle.RUNNING,
            generations=SnapshotGenerations(
                positions=generations["positions_generation"],
                open_orders=generations["open_orders_generation"],
                cash=generations["cash_generation"],
            ),
            created_at=sell_at,
        )
        sell_local_id = str(uuid4())
        sell_platform_id = f"shadow-{sell_local_id}"
        sell_managed = ManagedOrder(
            local_order_id=sell_local_id,
            intent=sell_intent,
            status=OrderStatus.LIVE,
            platform_order_id=sell_platform_id,
            reservation_pusd=Decimal("0"),
            updated_at=sell_at,
        )
        sell_shadow = ShadowOrder(
            shadow_order_id=f"shadow-order-{sell_local_id}",
            platform_order_id=sell_platform_id,
            intent=sell_intent,
            remaining_quantity=sell_intent.quantity,
            state="LIVE",
            created_at=sell_at,
            updated_at=sell_at,
        )
        assert (
            await repository.commit_shadow_submit(
                order=sell_managed,
                shadow_order=sell_shadow,
                now=sell_at,
                writer_fence=fence,
            )
            == sell_managed
        )
        sell_fill_at = sell_at + timedelta(seconds=1)
        sell_book = PublicBookSnapshot(
            token_id=sell_intent.token_id,
            generation="unknown-pnl-sell-fill",
            observed_at=sell_fill_at,
            best_bid=sell_intent.price,
            best_ask=sell_intent.price + Decimal("0.01"),
            bid_quantity=sell_intent.quantity,
            ask_quantity=sell_intent.quantity,
        )
        sell_fill = await ShadowExecutionPort(store=repository).simulate_cross(
            platform_order_id=sell_platform_id,
            observed_price=sell_book.best_bid,
            available_quantity=sell_book.bid_quantity,
            observed_at=sell_fill_at,
            persist=False,
        )
        assert sell_fill is not None
        sold = await repository.apply_shadow_fill(
            order=sell_managed,
            fill=sell_fill,
            book=sell_book,
            now=sell_fill_at,
            writer_fence=fence,
        )
        assert sold is not None and sold.status is OrderStatus.FILLED
        assert (
            await repository._pool.fetchval(
                """SELECT pnl_known FROM agent_poly.accounting_snapshots
                   ORDER BY captured_at DESC,snapshot_id DESC LIMIT 1"""
            )
            is False
        )

        async with repository._pool.acquire() as connection:
            transaction = connection.transaction()
            await transaction.start()
            takeover = None
            try:
                await repository._require_shadow_writer(
                    connection,
                    writer_fence=fence,
                )
                await connection.execute(
                    """UPDATE agent_poly.writer_leases
                       SET leased_until=clock_timestamp() - interval '1 second'
                       WHERE lease_name='runtime-writer'"""
                )
                takeover = asyncio.create_task(
                    repository.acquire_writer_lease(
                        lease_name="runtime-writer",
                        holder_id="postgres-takeover-test",
                        now=database_now,
                        lease_seconds=30,
                    )
                )
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(takeover), timeout=0.05)
            except BaseException:
                await transaction.rollback()
                if takeover is not None:
                    takeover.cancel()
                raise
            await transaction.commit()
            assert await takeover == fence + 1
    finally:
        await repository.close()
