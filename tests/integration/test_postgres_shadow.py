from __future__ import annotations

import os
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from agent_poly.adapters.polymarket_public import PublicBookSnapshot
from agent_poly.domain.enums import Lifecycle, OrderSide, OrderStatus
from agent_poly.domain.models import ManagedOrder, OrderIntent, SnapshotGenerations
from agent_poly.persistence.postgres import PostgresRepository
from agent_poly.runtime.shadow import ShadowExecutionPort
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
               heartbeat_at=NULL,started_at=NULL,last_error=NULL WHERE singleton"""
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
        await repository.replace_markets(snapshot=frozen)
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
        assert (await repository.list_markets(limit=1))[0].token_midpoints == (
            Decimal("0.50"),
            Decimal("0.50"),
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
            initial_cash_pusd=Decimal("200"), now=fixed_now
        )
        fence = await repository.acquire_writer_lease(
            lease_name="runtime-writer",
            holder_id="postgres-test",
            now=fixed_now,
            lease_seconds=30,
        )
        assert fence is not None
        assert await repository.heartbeat_runtime(
            holder_id="postgres-test", fence_token=fence, now=fixed_now, last_error=None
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
        assert await repository.reserve(intent.intent_id, intent.max_loss_pusd)
        port = ShadowExecutionPort(store=repository)
        submitted = await port.submit(intent)
        assert submitted.platform_order_id is not None
        managed = ManagedOrder(
            local_order_id=str(uuid4()),
            intent=intent,
            status=OrderStatus.LIVE,
            platform_order_id=submitted.platform_order_id,
            reservation_pusd=intent.max_loss_pusd,
            updated_at=fixed_now,
        )
        await repository.put_managed_order(managed)

        async def apply(generation: str, quantity: str, second: int, writer_fence: int):
            current = (await repository.list_managed_orders())[0]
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
            return await repository.apply_shadow_fill(
                order=current,
                fill=fill,
                book=book,
                now=observed_at,
                writer_fence=writer_fence,
            )

        partial = await apply("generation-1", "4", 1, fence)
        assert partial is not None and partial.status is OrderStatus.PARTIAL
        assert await apply("generation-1", "4", 2, fence) is None
        before = await repository._pool.fetchrow(
            """SELECT (SELECT count(*) FROM shadow.fills) AS fills,
               (SELECT count(*) FROM agent_poly.outbox) AS outbox,
               (SELECT quantity FROM agent_poly.positions LIMIT 1) AS quantity"""
        )
        with pytest.raises(RuntimeError, match="RUNTIME_WRITER_FENCE_LOST"):
            await apply("bad-fence", "1", 3, fence + 1)
        after = await repository._pool.fetchrow(
            """SELECT (SELECT count(*) FROM shadow.fills) AS fills,
               (SELECT count(*) FROM agent_poly.outbox) AS outbox,
               (SELECT quantity FROM agent_poly.positions LIMIT 1) AS quantity"""
        )
        assert dict(after) == dict(before)
        completed = await apply("generation-2", "100", 4, fence)
        assert completed is not None and completed.status is OrderStatus.FILLED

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
            "status": "FILLED",
            "filled_quantity": Decimal("10"),
            "reserved_loss_pusd": Decimal("0"),
        }
        assert dict(reservation) == {"state": "CONSUMED", "amount_pusd": Decimal("5")}
        assert dict(accounting) == {
            "cash_pusd": Decimal("195"),
            "equity_pusd": Decimal("200"),
            "total_exposure_pusd": Decimal("0"),
        }
    finally:
        await repository.close()
