from __future__ import annotations

import os
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from agent_poly.domain.models import FrozenCandidateSnapshot
from agent_poly.persistence.postgres import PostgresRepository
from tests.conftest import make_candidate

POSTGRES_URL = os.environ.get("AGENT_POLY_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not POSTGRES_URL, reason="AGENT_POLY_TEST_DATABASE_URL is not set"),
]


async def _reset(repository: PostgresRepository) -> None:
    await repository.apply_migrations(Path("migrations"))
    await repository._pool.execute(
        """TRUNCATE agent_poly.market_snapshots,agent_poly.markets,
           agent_poly.accounting_snapshots,agent_poly.writer_leases
           RESTART IDENTITY CASCADE"""
    )
    await repository._pool.execute(
        """UPDATE agent_poly.runtime_state SET writer_fence=0,
           account_state='HEALTHY',heartbeat_at=NULL,last_error=NULL,
           positions_generation=0,open_orders_generation=0,cash_generation=0
           WHERE singleton"""
    )


@pytest.mark.asyncio
async def test_postgres_snapshot_lineage_round_trips_exact_payload_and_replay(fixed_now) -> None:
    assert POSTGRES_URL is not None
    repository = await PostgresRepository.connect(POSTGRES_URL)
    try:
        await _reset(repository)
        database_now = await repository._pool.fetchval("SELECT clock_timestamp()")
        fence = await repository.acquire_writer_lease(
            lease_name="runtime-writer",
            holder_id="snapshot-lineage",
            now=database_now,
            lease_seconds=30,
        )
        assert fence == 1
        runtime = await repository.read_runtime_state()
        assert runtime["writer_fence"] == fence
        assert runtime["heartbeat_at"] is None

        first_candidate = make_candidate(
            fixed_now + timedelta(seconds=1),
            condition_id="lineage-first",
            expected_daily="1",
        )
        second_candidate = make_candidate(
            fixed_now + timedelta(seconds=2),
            condition_id="lineage-second",
            expected_daily="9",
        )
        first = FrozenCandidateSnapshot(
            snapshot_id="snapshot-lineage-first",
            generated_at=fixed_now + timedelta(seconds=10),
            # Deliberately differs from mutable projection ranking order.
            candidates=(first_candidate, second_candidate),
            current_condition_ids=(second_candidate.condition_id,),
        )
        await repository.publish_market_snapshot(snapshot=first, writer_fence=fence)
        restored = await repository.get_latest_snapshot()
        assert restored == first
        assert restored.sha256() == first.sha256()
        assert restored.generated_at != max(item.market_data_at for item in restored.candidates)
        assert tuple(item.condition_id for item in restored.candidates) == (
            "lineage-first",
            "lineage-second",
        )
        assert restored.current_condition_ids == ("lineage-second",)

        first_rows = await repository._pool.fetch(
            """SELECT snapshot_sequence,snapshot_sha256,snapshot,generated_at,inserted_at
               FROM agent_poly.market_snapshots ORDER BY snapshot_sequence"""
        )
        assert len(first_rows) == 1
        assert first_rows[0]["snapshot_sha256"] == first.sha256()
        await repository.publish_market_snapshot(snapshot=first, writer_fence=fence)
        assert (
            await repository._pool.fetchval("SELECT count(*) FROM agent_poly.market_snapshots") == 1
        )

        conflict = first.model_copy(
            update={
                "candidates": (
                    first_candidate.model_copy(update={"question": "conflicting payload"}),
                    second_candidate,
                )
            }
        )
        with pytest.raises(RuntimeError, match="MARKET_SNAPSHOT_ID_CONFLICT"):
            await repository.publish_market_snapshot(snapshot=conflict, writer_fence=fence)
        assert await repository.get_latest_snapshot() == first

        newest_candidate = make_candidate(
            fixed_now + timedelta(seconds=20),
            condition_id="lineage-newest",
            expected_daily="3",
        )
        newest = FrozenCandidateSnapshot(
            snapshot_id="snapshot-lineage-newest",
            generated_at=fixed_now + timedelta(seconds=30),
            candidates=(newest_candidate,),
            current_condition_ids=(newest_candidate.condition_id,),
        )
        await repository.publish_market_snapshot(snapshot=newest, writer_fence=fence)
        assert await repository.get_latest_snapshot() == newest
        assert (
            await repository._pool.fetchval("SELECT count(*) FROM agent_poly.market_snapshots") == 2
        )
        assert tuple(item.condition_id for item in await repository.list_markets()) == (
            newest_candidate.condition_id,
        )

        # Replaying an older immutable ID is a no-op; it cannot roll back the latest projection.
        await repository.publish_market_snapshot(snapshot=first, writer_fence=fence)
        assert await repository.get_latest_snapshot() == newest
        assert tuple(item.condition_id for item in await repository.list_markets()) == (
            newest_candidate.condition_id,
        )
    finally:
        await repository.close()


@pytest.mark.asyncio
async def test_postgres_writer_takeover_fences_first_tick_mutations_and_uses_database_clock(
    fixed_now,
) -> None:
    assert POSTGRES_URL is not None
    repository = await PostgresRepository.connect(POSTGRES_URL)
    try:
        await _reset(repository)
        database_now = await repository._pool.fetchval("SELECT clock_timestamp()")
        first = await repository.acquire_writer_lease(
            lease_name="runtime-writer",
            holder_id="shared-holder",
            now=database_now,
            lease_seconds=30,
        )
        assert first == 1

        # Caller time cannot force takeover while the database-clock lease is still active.
        denied = await repository.acquire_writer_lease(
            lease_name="runtime-writer",
            holder_id="other-holder",
            now=fixed_now + timedelta(days=365),
            lease_seconds=30,
        )
        assert denied is None
        assert await repository.renew_writer_lease(
            lease_name="runtime-writer",
            holder_id="shared-holder",
            fence_token=first,
            now=fixed_now - timedelta(days=365),
            lease_seconds=30,
        )

        # A second process reusing holder_id still creates a new writer epoch immediately.
        second = await repository.acquire_writer_lease(
            lease_name="runtime-writer",
            holder_id="shared-holder",
            now=database_now,
            lease_seconds=30,
        )
        assert second == 2
        runtime = await repository.read_runtime_state()
        assert runtime["writer_fence"] == second
        assert runtime["heartbeat_at"] is None
        before_stale_heartbeat = {
            key: runtime[key]
            for key in ("writer_fence", "heartbeat_at", "last_error", "updated_at")
        }
        assert not await repository.heartbeat_runtime(
            holder_id="shared-holder",
            fence_token=first,
            now=database_now,
            last_error="stale heartbeat",
        )
        after_stale_heartbeat = await repository.read_runtime_state()
        assert {
            key: after_stale_heartbeat[key]
            for key in ("writer_fence", "heartbeat_at", "last_error", "updated_at")
        } == before_stale_heartbeat

        snapshot = FrozenCandidateSnapshot(
            snapshot_id="takeover-snapshot",
            generated_at=fixed_now,
            candidates=(make_candidate(fixed_now, condition_id="takeover-market"),),
        )
        with pytest.raises(RuntimeError, match="RUNTIME_WRITER_FENCE_LOST"):
            await repository.publish_market_snapshot(snapshot=snapshot, writer_fence=first)
        with pytest.raises(RuntimeError, match="RUNTIME_WRITER_FENCE_LOST"):
            await repository.initialize_shadow_accounting(
                initial_cash_pusd=Decimal("200"),
                now=database_now,
                writer_fence=first,
            )
        with pytest.raises(RuntimeError, match="RUNTIME_WRITER_FENCE_LOST"):
            await repository.set_account_unknown(
                reason="stale writer",
                now=database_now,
                writer_fence=first,
            )
        assert await repository.get_latest_snapshot() is None
        assert (await repository.accounting_summary())["available"] is False
        assert (await repository.read_runtime_state())["account_state"] == "HEALTHY"

        # The current fence is usable before its first heartbeat without fabricating liveness.
        await repository.publish_market_snapshot(snapshot=snapshot, writer_fence=second)
        await repository.initialize_shadow_accounting(
            initial_cash_pusd=Decimal("200"),
            now=database_now,
            writer_fence=second,
        )
        await repository.set_account_unknown(
            reason="current writer",
            now=database_now,
            writer_fence=second,
        )
        assert await repository.get_latest_snapshot() == snapshot
        assert (await repository.accounting_summary())["available"] is True
        current_runtime = await repository.read_runtime_state()
        assert current_runtime["account_state"] == "UNKNOWN"
        assert current_runtime["heartbeat_at"] is None
    finally:
        await repository.close()
