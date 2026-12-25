from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import asyncpg

from agent_poly.application.records import (
    AgentJob,
    AgentProposalRecord,
    IdempotentResponse,
    KillSwitchState,
    RotationIntentRecord,
)
from agent_poly.domain.enums import (
    AgentDecision,
    AgentMode,
    IntentStatus,
    JobStatus,
    Lifecycle,
    OrderSide,
    OrderStatus,
)
from agent_poly.domain.models import (
    FrozenCandidateSnapshot,
    ManagedOrder,
    MarketCandidate,
    OrderIntent,
    StrategyState,
)
from agent_poly.domain.policy import SignedRotationPolicy
from agent_poly.domain.types import require_utc


def _json(value: Any) -> str:
    if hasattr(value, "model_dump_json"):
        return value.model_dump_json()
    return json.dumps(
        value,
        default=_json_scalar,
        separators=(",", ":"),
        sort_keys=True,
    )


def _json_scalar(value: Any) -> str:
    if isinstance(value, Decimal | UUID):
        return str(value)
    if isinstance(value, date | datetime):
        return value.isoformat()
    raise TypeError(f"unsupported JSON scalar: {type(value).__name__}")


def _encode_json(value: Any) -> str:
    # Most repository statements already pass canonical JSON strings to explicit ::jsonb
    # parameters. Preserve those strings; encode only native Python objects.
    return value if isinstance(value, str) else _json(value)


class PostgresRepository:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, database_url: str) -> PostgresRepository:
        async def configure(connection: asyncpg.Connection) -> None:
            for type_name in ("json", "jsonb"):
                await connection.set_type_codec(
                    type_name,
                    schema="pg_catalog",
                    encoder=_encode_json,
                    decoder=json.loads,
                    format="text",
                )

        pool = await asyncpg.create_pool(
            database_url,
            min_size=1,
            max_size=5,
            command_timeout=10,
            init=configure,
        )
        return cls(pool)

    async def close(self) -> None:
        await self._pool.close()

    async def ping(self) -> bool:
        return bool(await self._pool.fetchval("SELECT true"))

    async def apply_migrations(self, migrations_dir: Path) -> None:
        # Used only by the dedicated migration process/CLI, never by API or runtime startup.
        for path in sorted(migrations_dir.glob("*.sql")):  # noqa: ASYNC240
            sql = path.read_text(encoding="utf-8")
            await self._pool.execute(sql)

    async def create_agent_job(
        self,
        *,
        snapshot: FrozenCandidateSnapshot,
        requested_by: str,
        idempotency_key: str,
        now: Any,
        max_jobs_since: Any,
        max_jobs: int,
    ) -> tuple[AgentJob, bool]:
        now = require_utc(now, field="now")
        async with self._pool.acquire() as connection, connection.transaction():
            existing = await connection.fetchrow(
                "SELECT * FROM agent_poly.agent_jobs WHERE idempotency_key=$1 FOR UPDATE",
                idempotency_key,
            )
            if existing:
                return self._job(existing), False
            count = await connection.fetchval(
                "SELECT count(*) FROM agent_poly.agent_jobs WHERE created_at >= $1",
                max_jobs_since,
            )
            if int(count) >= max_jobs:
                raise RuntimeError("AGENT_JOB_BUDGET_EXHAUSTED")
            duplicate = await connection.fetchrow(
                """
                SELECT * FROM agent_poly.agent_jobs
                WHERE snapshot_sha256=$1 AND created_at >= $2
                ORDER BY created_at DESC LIMIT 1 FOR UPDATE
                """,
                snapshot.sha256(),
                max_jobs_since,
            )
            if duplicate:
                return self._job(duplicate), False
            row = await connection.fetchrow(
                """
                INSERT INTO agent_poly.agent_jobs(
                    job_id,snapshot_id,snapshot_sha256,snapshot,status,requested_by,
                    idempotency_key,created_at
                ) VALUES($1,$2,$3,$4::jsonb,'QUEUED',$5,$6,$7) RETURNING *
                """,
                uuid4(),
                snapshot.snapshot_id,
                snapshot.sha256(),
                snapshot.model_dump_json(),
                requested_by,
                idempotency_key,
                now,
            )
            return self._job(row), True

    async def claim_agent_job(
        self, *, worker_id: str, now: Any, lease_seconds: int
    ) -> AgentJob | None:
        now = require_utc(now, field="now")
        lease_token = uuid4()
        row = await self._pool.fetchrow(
            """
            WITH candidate AS (
                SELECT job_id FROM agent_poly.agent_jobs
                WHERE status='QUEUED' OR (status='LEASED' AND leased_until < $1)
                ORDER BY created_at
                FOR UPDATE SKIP LOCKED LIMIT 1
            )
            UPDATE agent_poly.agent_jobs AS job
            SET status='LEASED', lease_token=$2, leased_by=$3,
                leased_until=$1 + ($4 * interval '1 second'),
                attempt_count=attempt_count+1
            FROM candidate WHERE job.job_id=candidate.job_id
            RETURNING job.*
            """,
            now,
            lease_token,
            worker_id,
            lease_seconds,
        )
        return None if row is None else self._job(row)

    async def complete_agent_job(
        self,
        *,
        job_id: UUID,
        lease_token: UUID,
        proposal: AgentProposalRecord,
        now: Any,
    ) -> bool:
        now = require_utc(now, field="now")
        async with self._pool.acquire() as connection, connection.transaction():
            changed = await connection.fetchval(
                """
                UPDATE agent_poly.agent_jobs SET status='COMPLETED',completed_at=$3,
                    leased_until=NULL,leased_by=NULL
                WHERE job_id=$1 AND lease_token=$2 AND status='LEASED'
                RETURNING job_id
                """,
                job_id,
                lease_token,
                now,
            )
            if changed is None:
                return False
            await connection.execute(
                """
                INSERT INTO agent_poly.agent_proposals(
                    proposal_id,job_id,decision,mode,target_condition_ids,relative_weights,
                    rationale_by_condition,portfolio_rationale,confidence,risk_notes,snapshot_sha256,
                    model_contract_sha256,provider,model_name,input_tokens,output_tokens,
                    estimated_cost_usd,generated_at,expires_at,validation_status,rejection_reasons
                ) VALUES(
                    $1,$2,$3,$4,$5::jsonb,$6::jsonb,$7::jsonb,$8,$9,$10::jsonb,$11,$12,
                    $13,$14,$15,$16,$17,$18,$19,$20,$21::jsonb
                )
                """,
                proposal.proposal_id,
                proposal.job_id,
                proposal.decision.value,
                proposal.mode.value,
                _json(proposal.target_condition_ids),
                _json(proposal.relative_weights),
                _json({}),
                proposal.portfolio_rationale,
                proposal.confidence,
                _json(()),
                proposal.snapshot_sha256,
                proposal.model_contract_sha256,
                proposal.provider,
                proposal.model_name,
                proposal.input_tokens,
                proposal.output_tokens,
                proposal.estimated_cost_usd,
                proposal.generated_at,
                proposal.expires_at,
                proposal.validation_status,
                _json(proposal.rejection_reasons),
            )
        return True

    async def hold_agent_job(
        self,
        *,
        job_id: UUID,
        lease_token: UUID,
        reason: str,
        now: Any,
    ) -> bool:
        changed = await self._pool.fetchval(
            """
            UPDATE agent_poly.agent_jobs SET status='HOLD',hold_reason=$3,completed_at=$4,
                leased_until=NULL,leased_by=NULL
            WHERE job_id=$1 AND lease_token=$2 AND status='LEASED' RETURNING job_id
            """,
            job_id,
            lease_token,
            reason[:1000],
            require_utc(now, field="now"),
        )
        return changed is not None

    async def list_agent_jobs(self, *, limit: int = 100) -> list[AgentJob]:
        rows = await self._pool.fetch(
            "SELECT * FROM agent_poly.agent_jobs ORDER BY created_at DESC LIMIT $1", limit
        )
        return [self._job(row) for row in rows]

    async def list_agent_proposals(self, *, limit: int = 100) -> list[AgentProposalRecord]:
        rows = await self._pool.fetch(
            "SELECT * FROM agent_poly.agent_proposals ORDER BY generated_at DESC LIMIT $1", limit
        )
        return [self._proposal(row) for row in rows]

    async def get_agent_proposal(self, *, proposal_id: UUID) -> AgentProposalRecord | None:
        row = await self._pool.fetchrow(
            "SELECT * FROM agent_poly.agent_proposals WHERE proposal_id=$1",
            proposal_id,
        )
        return None if row is None else self._proposal(row)

    async def get_latest_snapshot(self) -> FrozenCandidateSnapshot | None:
        row = await self._pool.fetchrow(
            """SELECT snapshot_id,snapshot_sha256,snapshot,generated_at
               FROM agent_poly.market_snapshots
               ORDER BY snapshot_sequence DESC LIMIT 1"""
        )
        return None if row is None else self._market_snapshot(row)

    async def list_markets(self, *, limit: int = 100) -> list[MarketCandidate]:
        rows = await self._pool.fetch(
            "SELECT * FROM agent_poly.markets ORDER BY expected_daily_pusd DESC LIMIT $1", limit
        )
        return [self._market(row) for row in rows]

    async def publish_market_snapshot(
        self, *, snapshot: FrozenCandidateSnapshot, writer_fence: int
    ) -> None:
        await self.replace_markets(snapshot=snapshot, writer_fence=writer_fence)

    async def replace_markets(
        self, *, snapshot: FrozenCandidateSnapshot, writer_fence: int
    ) -> None:
        snapshot_sha256 = snapshot.sha256()
        async with self._pool.acquire() as connection, connection.transaction():
            await self._require_shadow_writer(connection, writer_fence=writer_fence)
            # Serialize append and projection updates so concurrent scans cannot publish a newer
            # lineage row while an older projection is still being written.
            await connection.execute(
                "LOCK TABLE agent_poly.market_snapshots IN SHARE ROW EXCLUSIVE MODE"
            )
            inserted = await connection.fetchval(
                """INSERT INTO agent_poly.market_snapshots(
                       snapshot_id,snapshot_sha256,snapshot,generated_at
                   ) VALUES($1,$2,$3::jsonb,$4)
                   ON CONFLICT(snapshot_id) DO NOTHING
                   RETURNING snapshot_sequence""",
                snapshot.snapshot_id,
                snapshot_sha256,
                snapshot.model_dump_json(),
                snapshot.generated_at,
            )
            persisted = await connection.fetchrow(
                """SELECT snapshot_id,snapshot_sha256,snapshot,generated_at
                   FROM agent_poly.market_snapshots WHERE snapshot_id=$1""",
                snapshot.snapshot_id,
            )
            if persisted is None:
                raise RuntimeError("MARKET_SNAPSHOT_PERSIST_FAILED")
            restored = self._market_snapshot(persisted)
            if restored != snapshot or persisted["snapshot_sha256"] != snapshot_sha256:
                raise RuntimeError("MARKET_SNAPSHOT_ID_CONFLICT")
            if inserted is None:
                # The first publication and its current projection are one transaction. An exact
                # replay is therefore a no-op and must not rewrite an already newer projection.
                return
            await connection.executemany(
                """
                INSERT INTO agent_poly.markets(
                    condition_id,question,token_ids,token_midpoints,accepting_orders,closed,neg_risk,live_sports,
                    midpoint,expected_daily_pusd,reward_min_size,reward_max_spread,
                    token_best_bids,token_best_asks,token_tick_sizes,
                    minimum_capital_pusd,competition,event_group,market_data_at,economics_at,end_at,
                    source_snapshot_id
                ) VALUES(
                    $1,$2,$3::jsonb,$4::jsonb,$5,$6,$7,$8,$9,
                    $10,$11,$12,$13::jsonb,$14::jsonb,$15::jsonb,$16,$17,$18,$19,$20,$21,$22
                )
                ON CONFLICT(condition_id) DO UPDATE SET
                    question=excluded.question,
                    token_ids=excluded.token_ids,
                    token_midpoints=excluded.token_midpoints,
                    accepting_orders=excluded.accepting_orders,
                    closed=excluded.closed,
                    neg_risk=excluded.neg_risk,
                    live_sports=excluded.live_sports,
                    midpoint=excluded.midpoint,
                    expected_daily_pusd=excluded.expected_daily_pusd,
                    reward_min_size=excluded.reward_min_size,
                    reward_max_spread=excluded.reward_max_spread,
                    token_best_bids=excluded.token_best_bids,
                    token_best_asks=excluded.token_best_asks,
                    token_tick_sizes=excluded.token_tick_sizes,
                    minimum_capital_pusd=excluded.minimum_capital_pusd,
                    competition=excluded.competition,
                    event_group=excluded.event_group,
                    market_data_at=excluded.market_data_at,
                    economics_at=excluded.economics_at,
                    end_at=excluded.end_at,
                    source_snapshot_id=excluded.source_snapshot_id,
                    updated_at=clock_timestamp()
                """,
                [
                    (
                        item.condition_id,
                        item.question,
                        _json(item.token_ids),
                        _json(item.token_midpoints),
                        item.accepting_orders,
                        item.closed,
                        item.neg_risk,
                        item.live_sports,
                        item.midpoint,
                        item.expected_daily_pusd,
                        item.reward_min_size,
                        item.reward_max_spread,
                        None if item.token_best_bids is None else _json(item.token_best_bids),
                        None if item.token_best_asks is None else _json(item.token_best_asks),
                        None if item.token_tick_sizes is None else _json(item.token_tick_sizes),
                        item.minimum_capital_pusd,
                        item.competition,
                        item.event_group,
                        item.market_data_at,
                        item.economics_at,
                        item.end_at,
                        snapshot.snapshot_id,
                    )
                    for item in snapshot.candidates
                ],
            )
            await connection.execute(
                """
                DELETE FROM agent_poly.markets AS market
                WHERE NOT (market.condition_id = ANY($1::text[]))
                  AND NOT EXISTS (
                      SELECT 1 FROM agent_poly.strategies AS strategy
                      WHERE strategy.condition_id=market.condition_id
                  )
                """,
                [item.condition_id for item in snapshot.candidates],
            )

    async def list_strategy_states(self) -> tuple[StrategyState, ...]:
        rows = await self._pool.fetch(
            """
            SELECT s.*,
                COALESCE((
                    SELECT sum(quantity) FROM agent_poly.positions p
                    WHERE p.condition_id=s.condition_id
                ),0) AS position_quantity,
                COALESCE((
                    SELECT sum(quantity-filled_quantity) FROM agent_poly.orders o
                    WHERE o.strategy_id=s.strategy_id
                      AND o.side='BUY'
                      AND o.status IN ('LIVE','PARTIAL','CANCEL_PENDING','UNKNOWN')
                ),0) AS open_buy_quantity
            FROM agent_poly.strategies s ORDER BY created_at
            """
        )
        return tuple(
            StrategyState(
                strategy_id=str(row["strategy_id"]),
                condition_id=row["condition_id"],
                lifecycle=Lifecycle(row["lifecycle"]),
                allocated_capital_pusd=row["allocated_capital_pusd"],
                expected_daily_pusd=row["expected_daily_pusd"],
                position_quantity=row["position_quantity"],
                open_buy_quantity=row["open_buy_quantity"],
                stopped_at=row["stopped_at"],
            )
            for row in rows
        )

    async def read_runtime_state(self) -> dict[str, Any]:
        row = await self._pool.fetchrow("SELECT * FROM agent_poly.runtime_state WHERE singleton")
        return {} if row is None else dict(row)

    async def list_orders(self, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self._pool.fetch(
            "SELECT * FROM agent_poly.orders ORDER BY updated_at DESC LIMIT $1", limit
        )
        return [dict(row) for row in rows]

    async def list_positions(self, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self._pool.fetch(
            "SELECT * FROM agent_poly.positions ORDER BY observed_at DESC LIMIT $1", limit
        )
        return [dict(row) for row in rows]

    async def accounting_summary(self) -> dict[str, Any]:
        row = await self._pool.fetchrow(
            """SELECT * FROM agent_poly.accounting_snapshots
               ORDER BY captured_at DESC,snapshot_id DESC LIMIT 1"""
        )
        return {
            "available": row is not None,
            "snapshot": None if row is None else dict(row),
        }

    async def initialize_shadow_accounting(
        self, *, initial_cash_pusd: object, now: Any, writer_fence: int
    ) -> None:
        now = require_utc(now, field="now")
        async with self._pool.acquire() as connection, connection.transaction():
            # The locked writer rows serialize the empty-ledger check with insertion and ensure a
            # worker that lost its lease cannot create a second opening cash boundary.
            await self._require_shadow_writer(connection, writer_fence=writer_fence)
            exists = await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM agent_poly.accounting_snapshots)"
            )
            if exists:
                return
            await connection.execute(
                """
                INSERT INTO agent_poly.accounting_snapshots(
                    snapshot_id,cash_pusd,equity_pusd,intraday_pnl_pusd,total_exposure_pusd,
                    pnl_known,captured_at,evidence_hash
                ) VALUES($1,$2,$2,0,0,true,$3,'shadow-opening-boundary')
                ON CONFLICT(evidence_hash) DO NOTHING
                """,
                uuid4(),
                initial_cash_pusd,
                now,
            )

    async def list_risk_events(self, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self._pool.fetch(
            "SELECT * FROM agent_poly.risk_events ORDER BY created_at DESC LIMIT $1", limit
        )
        return [dict(row) for row in rows]

    async def list_audit(self, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self._pool.fetch(
            "SELECT * FROM agent_poly.audit_log ORDER BY sequence_id DESC LIMIT $1", limit
        )
        return [dict(row) for row in rows]

    async def list_rotation_intents(self, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self._pool.fetch(
            "SELECT * FROM agent_poly.rotation_intents ORDER BY created_at DESC LIMIT $1", limit
        )
        return [dict(row) for row in rows]

    async def policy_view(self, *, now: Any) -> dict[str, Any] | None:
        row = await self._pool.fetchrow(
            """
            SELECT policy_id,policy_sha256,policy,signature_valid,
                   valid_from,valid_until,installed_at
            FROM agent_poly.rotation_policies
            ORDER BY installed_at DESC LIMIT 1
            """
        )
        if row is None:
            return None
        value = dict(row)
        value["active"] = bool(
            row["signature_valid"] and row["valid_from"] <= now <= row["valid_until"]
        )
        return value

    async def get_kill_switch(self) -> KillSwitchState:
        row = await self._pool.fetchrow(
            """SELECT engaged,revision,reason,actor,updated_at
               FROM agent_poly.kill_switch WHERE singleton"""
        )
        return KillSwitchState(**dict(row))

    async def set_kill_switch(
        self,
        *,
        engaged: bool,
        expected_revision: int,
        reason: str,
        actor: str,
        now: Any,
    ) -> KillSwitchState | None:
        row = await self._pool.fetchrow(
            """
            UPDATE agent_poly.kill_switch
            SET engaged=$1,revision=revision+1,reason=$2,actor=$3,updated_at=$4
            WHERE singleton AND revision=$5
            RETURNING engaged,revision,reason,actor,updated_at
            """,
            engaged,
            reason,
            actor,
            require_utc(now, field="now"),
            expected_revision,
        )
        return None if row is None else KillSwitchState(**dict(row))

    async def can_clear_kill_switch(self) -> tuple[bool, tuple[str, ...]]:
        reasons: list[str] = []
        state = await self._pool.fetchrow(
            "SELECT account_state FROM agent_poly.runtime_state WHERE singleton"
        )
        if state is None or state["account_state"] != "HEALTHY":
            reasons.append("ACCOUNT_NOT_HEALTHY")
        unknown_orders = await self._pool.fetchval(
            "SELECT count(*) FROM agent_poly.orders WHERE status='UNKNOWN'"
        )
        if unknown_orders:
            reasons.append("UNKNOWN_ORDERS_PRESENT")
        accounting = await self._pool.fetchrow(
            """
            SELECT pnl_known FROM agent_poly.accounting_snapshots
            ORDER BY captured_at DESC,snapshot_id DESC LIMIT 1
            """
        )
        if accounting is None or not accounting["pnl_known"]:
            reasons.append("PNL_NOT_AUTHORITATIVE")
        return not reasons, tuple(reasons)

    async def set_strategy_lifecycle(
        self,
        *,
        strategy_id: UUID,
        lifecycle: str,
        expected_revision: int,
        now: Any,
    ) -> bool:
        if lifecycle not in {"PAUSED", "CLOSE_ONLY"}:
            return False
        changed = await self._pool.fetchval(
            """
            UPDATE agent_poly.strategies SET lifecycle=$2,revision=revision+1,updated_at=$4
            WHERE strategy_id=$1 AND revision=$3 RETURNING strategy_id
            """,
            strategy_id,
            lifecycle,
            expected_revision,
            require_utc(now, field="now"),
        )
        return changed is not None

    async def provider_cooldown_until(self, *, provider: str, model_name: str) -> Any:
        return await self._pool.fetchval(
            """
            SELECT cooldown_until FROM agent_poly.provider_cooldowns
            WHERE provider=$1 AND model_name=$2
            """,
            provider,
            model_name,
        )

    async def set_provider_cooldown(
        self, *, provider: str, model_name: str, cooldown_until: Any, reason: str
    ) -> None:
        await self._pool.execute(
            """
            INSERT INTO agent_poly.provider_cooldowns(provider,model_name,cooldown_until,reason)
            VALUES($1,$2,$3,$4)
            ON CONFLICT(provider,model_name) DO UPDATE SET
                cooldown_until=excluded.cooldown_until,reason=excluded.reason,updated_at=clock_timestamp()
            """,
            provider,
            model_name,
            cooldown_until,
            reason,
        )

    async def acquire_writer_lease(
        self, *, lease_name: str, holder_id: str, now: Any, lease_seconds: int
    ) -> int | None:
        now = require_utc(now, field="now")
        async with self._pool.acquire() as connection, connection.transaction():
            if lease_name == "runtime-writer":
                # Use the same runtime_state -> writer_leases lock order as fenced mutations.
                await connection.fetchrow(
                    "SELECT singleton FROM agent_poly.runtime_state WHERE singleton FOR UPDATE"
                )
            row = await connection.fetchrow(
                """
                INSERT INTO agent_poly.writer_leases(
                    lease_name,holder_id,fence_token,leased_until
                ) VALUES($1,$2,1,clock_timestamp() + ($3 * interval '1 second'))
                ON CONFLICT(lease_name) DO UPDATE SET
                    holder_id=excluded.holder_id,
                    fence_token=agent_poly.writer_leases.fence_token+1,
                    leased_until=clock_timestamp() + ($3 * interval '1 second'),
                    updated_at=clock_timestamp()
                WHERE agent_poly.writer_leases.leased_until < clock_timestamp()
                   OR agent_poly.writer_leases.holder_id=$2
                RETURNING fence_token
                """,
                lease_name,
                holder_id,
                lease_seconds,
            )
            if row is None:
                return None
            fence = int(row["fence_token"])
            if lease_name == "runtime-writer":
                await connection.execute(
                    """UPDATE agent_poly.runtime_state
                       SET writer_fence=$1,heartbeat_at=NULL,updated_at=$2
                       WHERE singleton""",
                    fence,
                    now,
                )
            return fence

    async def renew_writer_lease(
        self,
        *,
        lease_name: str,
        holder_id: str,
        fence_token: int,
        now: Any,
        lease_seconds: int,
    ) -> bool:
        require_utc(now, field="now")
        changed = await self._pool.fetchval(
            """
            UPDATE agent_poly.writer_leases
            SET leased_until=clock_timestamp() + ($4 * interval '1 second'),
                updated_at=clock_timestamp()
            WHERE lease_name=$1 AND holder_id=$2 AND fence_token=$3
              AND leased_until >= clock_timestamp()
            RETURNING fence_token
            """,
            lease_name,
            holder_id,
            fence_token,
            lease_seconds,
        )
        return changed is not None

    async def heartbeat_runtime(
        self, *, holder_id: str, fence_token: int, now: Any, last_error: str | None
    ) -> bool:
        now = require_utc(now, field="now")
        async with self._pool.acquire() as connection, connection.transaction():
            state = await connection.fetchrow(
                "SELECT writer_fence FROM agent_poly.runtime_state WHERE singleton FOR UPDATE"
            )
            lease = await connection.fetchrow(
                """SELECT holder_id,fence_token,leased_until,clock_timestamp() AS database_now
                   FROM agent_poly.writer_leases
                   WHERE lease_name='runtime-writer' FOR UPDATE"""
            )
            if (
                state is None
                or int(state["writer_fence"]) != fence_token
                or lease is None
                or lease["holder_id"] != holder_id
                or lease["fence_token"] != fence_token
                or lease["leased_until"] < lease["database_now"]
            ):
                return False
            await connection.execute(
                """UPDATE agent_poly.runtime_state
                   SET heartbeat_at=$1,last_error=$2,
                       started_at=COALESCE(started_at,$1),updated_at=$1
                   WHERE singleton""",
                now,
                last_error,
            )
            return True

    async def install_policy(
        self, *, signed_policy: SignedRotationPolicy, signature_valid: bool
    ) -> None:
        policy = signed_policy.policy
        await self._pool.execute(
            """
            INSERT INTO agent_poly.rotation_policies(
                policy_id,policy_sha256,policy,signature_base64,signature_valid,
                valid_from,valid_until
            ) VALUES($1,$2,$3::jsonb,$4,$5,$6,$7)
            ON CONFLICT(policy_id) DO UPDATE SET
                policy_sha256=excluded.policy_sha256,
                policy=excluded.policy,
                signature_base64=excluded.signature_base64,
                signature_valid=excluded.signature_valid,
                valid_from=excluded.valid_from,
                valid_until=excluded.valid_until,
                installed_at=clock_timestamp()
            """,
            policy.policy_id,
            policy.sha256(),
            policy.model_dump_json(),
            signed_policy.signature_base64,
            signature_valid,
            policy.valid_from,
            policy.valid_until,
        )

    async def active_policy(self, *, now: Any) -> SignedRotationPolicy | None:
        row = await self._pool.fetchrow(
            """
            SELECT policy,signature_base64 FROM agent_poly.rotation_policies
            WHERE signature_valid AND valid_from <= $1 AND valid_until >= $1
            ORDER BY installed_at DESC LIMIT 1
            """,
            now,
        )
        if row is None:
            return None
        return SignedRotationPolicy.model_validate(
            {"policy": row["policy"], "signature_base64": row["signature_base64"]}
        )

    async def pending_proposal(self, *, now: Any) -> AgentProposalRecord | None:
        row = await self._pool.fetchrow(
            """
            SELECT * FROM agent_poly.agent_proposals
            WHERE validation_status='PENDING'
            ORDER BY generated_at LIMIT 1
            """
        )
        return None if row is None else self._proposal(row)

    async def job_snapshot(self, *, job_id: UUID) -> FrozenCandidateSnapshot | None:
        value = await self._pool.fetchval(
            "SELECT snapshot FROM agent_poly.agent_jobs WHERE job_id=$1", job_id
        )
        return None if value is None else FrozenCandidateSnapshot.model_validate(value)

    async def record_proposal_validation(
        self,
        *,
        proposal_id: UUID,
        status: str,
        policy_sha256: str | None,
        reasons: tuple[str, ...],
        intent: RotationIntentRecord | None,
    ) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            changed = await connection.fetchval(
                """
                UPDATE agent_poly.agent_proposals
                SET validation_status=$2,validation_policy_sha256=$3,rejection_reasons=$4::jsonb
                WHERE proposal_id=$1 AND validation_status='PENDING'
                RETURNING proposal_id
                """,
                proposal_id,
                status,
                policy_sha256,
                _json(reasons),
            )
            if changed is None:
                return
            if intent is not None:
                await connection.execute(
                    """
                    INSERT INTO agent_poly.rotation_intents(
                        intent_id,proposal_id,policy_id,target_condition_ids,additions,
                        removals,close_only,status,rejection_reasons,created_at
                    ) VALUES($1,$2,$3,$4::jsonb,$5::jsonb,$6::jsonb,$7::jsonb,$8,$9::jsonb,$10)
                    """,
                    intent.intent_id,
                    intent.proposal_id,
                    intent.policy_id,
                    _json(intent.target_condition_ids),
                    _json(intent.additions),
                    _json(intent.removals),
                    _json(intent.close_only),
                    intent.status.value,
                    _json(intent.rejection_reasons),
                    intent.created_at,
                )

    async def latest_pending_intent(self) -> RotationIntentRecord | None:
        row = await self._pool.fetchrow(
            """
            SELECT * FROM agent_poly.rotation_intents
            WHERE status='PENDING' ORDER BY created_at LIMIT 1
            """
        )
        if row is None:
            return None
        return RotationIntentRecord(
            intent_id=row["intent_id"],
            proposal_id=row["proposal_id"],
            policy_id=row["policy_id"],
            target_condition_ids=tuple(row["target_condition_ids"]),
            additions=tuple(row["additions"]),
            removals=tuple(row["removals"]),
            close_only=tuple(row["close_only"]),
            status=IntentStatus(row["status"]),
            rejection_reasons=tuple(row["rejection_reasons"]),
            created_at=row["created_at"],
            applied_at=row["applied_at"],
        )

    async def apply_rotation_intent(
        self, *, intent_id: UUID, base_capital_pusd: object, now: Any
    ) -> bool:
        now = require_utc(now, field="now")
        async with self._pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                """
                SELECT * FROM agent_poly.rotation_intents
                WHERE intent_id=$1 AND status='PENDING' FOR UPDATE
                """,
                intent_id,
            )
            if row is None:
                return False
            removals = tuple(row["removals"])
            for condition_id in removals:
                has_inventory = await connection.fetchval(
                    """
                    SELECT EXISTS(
                        SELECT 1 FROM agent_poly.positions
                        WHERE condition_id=$1 AND quantity>0
                    ) OR EXISTS(
                        SELECT 1 FROM agent_poly.orders
                        WHERE condition_id=$1 AND side='BUY'
                          AND status IN ('LIVE','PARTIAL','CANCEL_PENDING','UNKNOWN')
                    )
                    """,
                    condition_id,
                )
                lifecycle = "CLOSE_ONLY" if has_inventory else "STOPPED"
                await connection.execute(
                    """
                    UPDATE agent_poly.strategies
                    SET lifecycle=$2,revision=revision+1,
                        stopped_at=CASE WHEN $2='STOPPED' THEN $3 ELSE stopped_at END,
                        updated_at=$3
                    WHERE condition_id=$1 AND lifecycle<>'STOPPED'
                    """,
                    condition_id,
                    lifecycle,
                    now,
                )
            blocking = await connection.fetchval(
                """
                SELECT count(*) FROM agent_poly.strategies
                WHERE condition_id=ANY($1::text[]) AND lifecycle='CLOSE_ONLY'
                """,
                list(removals),
            )
            if blocking:
                return False
            active_count = int(
                await connection.fetchval(
                    "SELECT count(*) FROM agent_poly.strategies WHERE lifecycle<>'STOPPED'"
                )
            )
            for condition_id in tuple(row["additions"]):
                if active_count >= 3:
                    return False
                market = await connection.fetchrow(
                    "SELECT expected_daily_pusd FROM agent_poly.markets WHERE condition_id=$1",
                    condition_id,
                )
                if market is None:
                    return False
                await connection.execute(
                    """
                    INSERT INTO agent_poly.strategies(
                        strategy_id,condition_id,owner,lifecycle,allocated_capital_pusd,
                        expected_daily_pusd,created_at,updated_at
                    ) VALUES($1,$2,'AGENT','RUNNING',$3,$4,$5,$5)
                    """,
                    uuid4(),
                    condition_id,
                    base_capital_pusd,
                    market["expected_daily_pusd"],
                    now,
                )
                active_count += 1
            await connection.execute(
                """
                UPDATE agent_poly.rotation_intents
                SET status='APPLIED',applied_at=$2 WHERE intent_id=$1
                """,
                intent_id,
                now,
            )
            return True

    async def get_idempotent_response(
        self, *, scope: str, key: str, request_sha256: str, now: Any
    ) -> IdempotentResponse | None:
        row = await self._pool.fetchrow(
            """
            SELECT request_sha256,response_status,response_body FROM agent_poly.idempotency_keys
            WHERE scope=$1 AND idempotency_key=$2 AND expires_at>$3
            """,
            scope,
            key,
            require_utc(now, field="now"),
        )
        if row is None:
            return None
        if row["request_sha256"] != request_sha256:
            raise RuntimeError("IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST")
        return IdempotentResponse(status_code=row["response_status"], body=row["response_body"])

    async def pin_idempotent_request(
        self,
        *,
        scope: str,
        key: str,
        request_sha256: str,
        expires_at: Any,
    ) -> bool:
        """Atomically reserve a key for one request without recording a terminal result."""

        row = await self._pool.fetchrow(
            """
            INSERT INTO agent_poly.idempotency_keys AS existing(
                scope,idempotency_key,request_sha256,response_status,response_body,expires_at
            ) VALUES($1,$2,$3,102,$4::jsonb,$5)
            ON CONFLICT(scope,idempotency_key) DO UPDATE
            SET request_sha256=existing.request_sha256
            RETURNING request_sha256,response_status,response_body
            """,
            scope,
            key,
            request_sha256,
            _json({"state": "CLAIMED"}),
            require_utc(expires_at, field="expires_at"),
        )
        return bool(
            row is not None
            and row["request_sha256"] == request_sha256
            and row["response_status"] == 102
            and row["response_body"] == {"state": "CLAIMED"}
        )

    async def put_idempotent_response(
        self,
        *,
        scope: str,
        key: str,
        request_sha256: str,
        response: IdempotentResponse,
        expires_at: Any,
    ) -> None:
        await self._pool.execute(
            """
            INSERT INTO agent_poly.idempotency_keys(
                scope,idempotency_key,request_sha256,response_status,response_body,expires_at
            ) VALUES($1,$2,$3,$4,$5::jsonb,$6) ON CONFLICT DO NOTHING
            """,
            scope,
            key,
            request_sha256,
            response.status_code,
            _json(response.body),
            expires_at,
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
        now: Any,
    ) -> None:
        await self._pool.execute(
            """
            INSERT INTO agent_poly.audit_log(
                audit_id,actor,action,entity_type,entity_id,result,request_id,details,created_at
            ) VALUES($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9)
            """,
            uuid4(),
            actor,
            action,
            entity_type,
            entity_id,
            result,
            request_id,
            _json(details),
            require_utc(now, field="now"),
        )

    @staticmethod
    async def _require_shadow_writer(
        connection: asyncpg.Connection,
        *,
        writer_fence: int,
    ) -> asyncpg.Record:
        state = await connection.fetchrow(
            "SELECT * FROM agent_poly.runtime_state WHERE singleton FOR UPDATE"
        )
        if state is None or int(state["writer_fence"]) != writer_fence:
            raise RuntimeError("RUNTIME_WRITER_FENCE_LOST")
        lease = await connection.fetchrow(
            """SELECT holder_id,fence_token,leased_until,clock_timestamp() AS database_now
               FROM agent_poly.writer_leases
               WHERE lease_name='runtime-writer'
               FOR UPDATE"""
        )
        if (
            lease is None
            or not lease["holder_id"]
            or lease["fence_token"] != writer_fence
            or lease["leased_until"] < lease["database_now"]
        ):
            raise RuntimeError("RUNTIME_WRITER_FENCE_LOST")
        return state

    @staticmethod
    async def _require_shadow_buy_gates(
        connection: asyncpg.Connection,
        *,
        state: asyncpg.Record,
        orders: tuple[ManagedOrder, ...],
    ) -> None:
        buy_orders = tuple(order for order in orders if order.intent.side is OrderSide.BUY)
        if not buy_orders:
            return
        if state["account_state"] != "HEALTHY":
            raise RuntimeError("SHADOW_SUBMIT_ACCOUNT_NOT_HEALTHY")
        kill_switch = await connection.fetchrow(
            "SELECT engaged FROM agent_poly.kill_switch WHERE singleton FOR UPDATE"
        )
        if kill_switch is None or kill_switch["engaged"]:
            raise RuntimeError("SHADOW_SUBMIT_KILL_SWITCH_ENGAGED")
        strategy_ids = [UUID(order.intent.strategy_id) for order in buy_orders]
        strategies = await connection.fetch(
            """SELECT strategy_id,condition_id,owner,lifecycle
               FROM agent_poly.strategies
               WHERE strategy_id=ANY($1::uuid[])
               FOR UPDATE""",
            strategy_ids,
        )
        by_id = {row["strategy_id"]: row for row in strategies}
        for order in buy_orders:
            strategy = by_id.get(UUID(order.intent.strategy_id))
            if (
                strategy is None
                or strategy["owner"] != "AGENT"
                or strategy["lifecycle"] != "RUNNING"
                or strategy["condition_id"] != order.intent.condition_id
            ):
                raise RuntimeError("SHADOW_SUBMIT_STRATEGY_NOT_RUNNING")

    @staticmethod
    async def _latest_accounting_locked(
        connection: asyncpg.Connection,
    ) -> asyncpg.Record:
        accounting = await connection.fetchrow(
            """SELECT * FROM agent_poly.accounting_snapshots
               ORDER BY captured_at DESC, snapshot_id DESC LIMIT 1 FOR UPDATE"""
        )
        if accounting is None or accounting["cash_pusd"] is None:
            raise RuntimeError("ACCOUNTING_EVIDENCE_MISSING")
        return accounting

    @staticmethod
    async def _derived_exposure(connection: asyncpg.Connection) -> Decimal:
        return await connection.fetchval(
            """SELECT
                 COALESCE((
                   SELECT sum(amount_pusd)
                   FROM agent_poly.loss_budget_reservations
                   WHERE state='RESERVED'
                 ), 0)
                 + COALESCE((
                   SELECT sum(quantity * COALESCE(average_cost_pusd, 0))
                   FROM agent_poly.positions
                   WHERE quantity > 0
                 ), 0)"""
        )

    @staticmethod
    def _next_accounting_time(accounting: asyncpg.Record, now: datetime) -> datetime:
        captured_at = accounting["captured_at"]
        return captured_at + timedelta(microseconds=1) if captured_at >= now else now

    @staticmethod
    def _shadow_submit_shape_valid(*, order: ManagedOrder, shadow_order: Any) -> bool:
        return bool(
            order.status is OrderStatus.LIVE
            and order.platform_order_id
            and order.filled_quantity == 0
            and shadow_order.state == "LIVE"
            and shadow_order.platform_order_id == order.platform_order_id
            and shadow_order.intent == order.intent
            and shadow_order.remaining_quantity == order.intent.quantity
            and order.reservation_pusd
            == (order.intent.max_loss_pusd if order.intent.side is OrderSide.BUY else Decimal("0"))
        )

    @staticmethod
    def _managed_identity_matches(row: asyncpg.Record, order: ManagedOrder) -> bool:
        intent = order.intent
        return bool(
            row["local_order_id"] == UUID(order.local_order_id)
            and row["intent_id"] == UUID(intent.intent_id)
            and row["strategy_id"] == UUID(intent.strategy_id)
            and row["condition_id"] == intent.condition_id
            and row["token_id"] == intent.token_id
            and row["side"] == intent.side.value
            and row["price"] == intent.price
            and row["quantity"] == intent.quantity
            and row["max_loss_pusd"] == intent.max_loss_pusd
            and row["platform_order_id"] == order.platform_order_id
            and row["positions_generation"] == intent.generations.positions
            and row["open_orders_generation"] == intent.generations.open_orders
            and row["cash_generation"] == intent.generations.cash
        )

    @staticmethod
    def _shadow_identity_matches(
        row: asyncpg.Record, *, order: ManagedOrder, shadow_order: Any
    ) -> bool:
        intent = order.intent
        return bool(
            row["shadow_order_id"] == shadow_order.shadow_order_id
            and row["platform_order_id"] == order.platform_order_id
            and row["local_order_id"] == UUID(order.local_order_id)
            and row["intent_id"] == UUID(intent.intent_id)
            and row["condition_id"] == intent.condition_id
            and row["token_id"] == intent.token_id
            and row["side"] == intent.side.value
            and row["price"] == intent.price
            and row["quantity"] == intent.quantity
            and OrderIntent.model_validate(row["intent"]) == intent
        )

    @staticmethod
    async def _insert_managed_order(connection: asyncpg.Connection, order: ManagedOrder) -> None:
        intent = order.intent
        await connection.execute(
            """INSERT INTO agent_poly.orders(
                 local_order_id,intent_id,strategy_id,condition_id,token_id,side,price,quantity,
                 filled_quantity,max_loss_pusd,reserved_loss_pusd,status,platform_order_id,
                 positions_generation,open_orders_generation,cash_generation,reason,
                 created_at,updated_at
               ) VALUES(
                 $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19
               )""",
            UUID(order.local_order_id),
            UUID(intent.intent_id),
            UUID(intent.strategy_id),
            intent.condition_id,
            intent.token_id,
            intent.side.value,
            intent.price,
            intent.quantity,
            order.filled_quantity,
            intent.max_loss_pusd,
            order.reservation_pusd,
            order.status.value,
            order.platform_order_id,
            intent.generations.positions,
            intent.generations.open_orders,
            intent.generations.cash,
            order.reason,
            intent.created_at,
            order.updated_at,
        )

    @staticmethod
    async def _insert_shadow_order(
        connection: asyncpg.Connection, *, order: ManagedOrder, shadow_order: Any
    ) -> None:
        await connection.execute(
            """INSERT INTO shadow.orders(
                 shadow_order_id,platform_order_id,local_order_id,intent_id,intent,
                 condition_id,token_id,side,price,quantity,remaining_quantity,state,
                 created_at,updated_at
               ) VALUES($1,$2,$3,$4,$5::jsonb,$6,$7,$8,$9,$10,$11,$12,$13,$14)""",
            shadow_order.shadow_order_id,
            shadow_order.platform_order_id,
            UUID(order.local_order_id),
            UUID(order.intent.intent_id),
            shadow_order.intent.model_dump_json(),
            shadow_order.intent.condition_id,
            shadow_order.intent.token_id,
            shadow_order.intent.side.value,
            shadow_order.intent.price,
            shadow_order.intent.quantity,
            shadow_order.remaining_quantity,
            shadow_order.state,
            shadow_order.created_at,
            shadow_order.updated_at,
        )

    @staticmethod
    async def _insert_accounting_projection(
        connection: asyncpg.Connection,
        *,
        accounting: asyncpg.Record,
        exposure: Decimal,
        now: datetime,
        evidence_hash: str,
    ) -> None:
        await connection.execute(
            """INSERT INTO agent_poly.accounting_snapshots(
                 snapshot_id,cash_pusd,equity_pusd,intraday_pnl_pusd,total_exposure_pusd,
                 pnl_known,captured_at,evidence_hash
               ) VALUES($1,$2,$3,$4,$5,$6,$7,$8)""",
            uuid4(),
            accounting["cash_pusd"],
            accounting["equity_pusd"],
            accounting["intraday_pnl_pusd"],
            exposure,
            accounting["pnl_known"],
            PostgresRepository._next_accounting_time(accounting, now),
            evidence_hash,
        )

    async def _shadow_submit_replay_complete(
        self,
        connection: asyncpg.Connection,
        *,
        managed_row: asyncpg.Record,
        shadow_row: asyncpg.Record,
    ) -> bool:
        state_mapping = {
            "LIVE": "LIVE",
            "PARTIAL": "PARTIAL",
            "FILLED": "FILLED",
            "CANCELLED": "CANCELLED",
        }
        if state_mapping.get(managed_row["status"]) != shadow_row["state"]:
            return False
        reservation = await connection.fetchrow(
            """SELECT amount_pusd,state FROM agent_poly.loss_budget_reservations
               WHERE intent_id=$1""",
            managed_row["intent_id"],
        )
        if managed_row["side"] == "BUY":
            expected_state = {
                "LIVE": "RESERVED",
                "PARTIAL": "RESERVED",
                "FILLED": "CONSUMED",
                "CANCELLED": "RELEASED",
            }.get(managed_row["status"])
            if reservation is None or reservation["state"] != expected_state:
                return False
            if expected_state == "RESERVED" and (
                reservation["amount_pusd"] != managed_row["reserved_loss_pusd"]
            ):
                return False
        elif reservation is not None:
            return False
        outbox_count = await connection.fetchval(
            """SELECT count(*) FROM agent_poly.outbox
               WHERE topic='shadow.order.submitted' AND aggregate_id=$1""",
            str(managed_row["local_order_id"]),
        )
        accounting = await self._latest_accounting_locked(connection)
        exposure = await self._derived_exposure(connection)
        runtime_generation = await connection.fetchval(
            "SELECT open_orders_generation FROM agent_poly.runtime_state WHERE singleton"
        )
        return bool(
            outbox_count == 1
            and accounting["total_exposure_pusd"] == exposure
            and runtime_generation > managed_row["open_orders_generation"]
        )

    @staticmethod
    def _managed_order_with_shadow(
        managed_row: asyncpg.Record, shadow_row: asyncpg.Record
    ) -> ManagedOrder:
        return PostgresRepository._managed_order(managed_row).model_copy(
            update={"intent": OrderIntent.model_validate(shadow_row["intent"])}
        )

    async def put_shadow_order(self, order: Any) -> None:
        del order
        raise RuntimeError("SHADOW_ORDER_ATOMIC_COMMIT_REQUIRED")

    async def get_shadow_order_by_platform_id(self, platform_order_id: str) -> Any:
        row = await self._pool.fetchrow(
            "SELECT * FROM shadow.orders WHERE platform_order_id=$1", platform_order_id
        )
        if row is None:
            return None
        from agent_poly.runtime.shadow import ShadowOrder  # noqa: PLC0415

        return ShadowOrder(
            shadow_order_id=row["shadow_order_id"],
            platform_order_id=row["platform_order_id"],
            intent=OrderIntent.model_validate(row["intent"]),
            remaining_quantity=row["remaining_quantity"],
            state=row["state"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def put_shadow_fill(self, fill: Any) -> None:
        del fill
        raise RuntimeError("SHADOW_FILL_ATOMIC_COMMIT_REQUIRED")

    async def commit_shadow_submit(
        self,
        *,
        order: ManagedOrder,
        shadow_order: Any,
        now: Any,
        writer_fence: int,
    ) -> ManagedOrder:
        now = require_utc(now, field="now")
        if not self._shadow_submit_shape_valid(order=order, shadow_order=shadow_order):
            raise RuntimeError("SHADOW_SUBMIT_INVALID")
        if order.intent.side is OrderSide.BUY:
            raise RuntimeError("SHADOW_BUY_PAIR_REQUIRED")
        local_order_id = UUID(order.local_order_id)
        intent_id = UUID(order.intent.intent_id)
        platform_order_id = order.platform_order_id
        assert platform_order_id is not None

        async with self._pool.acquire() as connection, connection.transaction():
            state = await self._require_shadow_writer(
                connection,
                writer_fence=writer_fence,
            )
            managed_rows = await connection.fetch(
                """SELECT managed.*,strategy.lifecycle
                   FROM agent_poly.orders AS managed
                   JOIN agent_poly.strategies AS strategy USING(strategy_id)
                   WHERE managed.local_order_id=$1 OR managed.intent_id=$2
                      OR managed.platform_order_id=$3
                   FOR UPDATE OF managed""",
                local_order_id,
                intent_id,
                platform_order_id,
            )
            shadow_rows = await connection.fetch(
                """SELECT * FROM shadow.orders
                   WHERE shadow_order_id=$1 OR platform_order_id=$2
                      OR local_order_id=$3 OR intent_id=$4
                   FOR UPDATE""",
                shadow_order.shadow_order_id,
                platform_order_id,
                local_order_id,
                intent_id,
            )
            if managed_rows or shadow_rows:
                if (
                    len(managed_rows) == 1
                    and len(shadow_rows) == 1
                    and self._managed_identity_matches(managed_rows[0], order)
                    and self._shadow_identity_matches(
                        shadow_rows[0],
                        order=order,
                        shadow_order=shadow_order,
                    )
                ):
                    if await self._shadow_submit_replay_complete(
                        connection,
                        managed_row=managed_rows[0],
                        shadow_row=shadow_rows[0],
                    ):
                        return self._managed_order_with_shadow(managed_rows[0], shadow_rows[0])
                    raise RuntimeError("SHADOW_SUBMIT_AGGREGATE_INCOMPLETE")
                raise RuntimeError("SHADOW_SUBMIT_IDEMPOTENCY_CONFLICT")

            await self._require_shadow_buy_gates(
                connection,
                state=state,
                orders=(order,),
            )
            generations = order.intent.generations
            if (
                generations.positions != state["positions_generation"]
                or generations.open_orders != state["open_orders_generation"]
                or generations.cash != state["cash_generation"]
            ):
                raise RuntimeError("SNAPSHOT_GENERATION_STALE")
            await connection.execute(
                "LOCK TABLE agent_poly.loss_budget_reservations IN SHARE ROW EXCLUSIVE MODE"
            )
            if await connection.fetchval(
                """SELECT EXISTS(
                     SELECT 1 FROM agent_poly.loss_budget_reservations WHERE intent_id=$1
                   )""",
                intent_id,
            ):
                raise RuntimeError("SHADOW_SUBMIT_IDEMPOTENCY_CONFLICT")
            accounting = await self._latest_accounting_locked(connection)
            if order.intent.side is OrderSide.BUY:
                reserved = await connection.fetchval(
                    """SELECT COALESCE(sum(amount_pusd),0)
                       FROM agent_poly.loss_budget_reservations WHERE state='RESERVED'"""
                )
                if accounting["cash_pusd"] - reserved < order.reservation_pusd:
                    raise RuntimeError("LOSS_BUDGET_RESERVATION_DENIED")

            await self._insert_managed_order(connection, order)
            if order.intent.side is OrderSide.BUY:
                await connection.execute(
                    """INSERT INTO agent_poly.loss_budget_reservations(
                         intent_id,amount_pusd,state,created_at,updated_at
                       ) VALUES($1,$2,'RESERVED',$3,$3)""",
                    intent_id,
                    order.reservation_pusd,
                    now,
                )
            await self._insert_shadow_order(
                connection,
                order=order,
                shadow_order=shadow_order,
            )
            await connection.execute(
                """UPDATE agent_poly.runtime_state
                   SET open_orders_generation=open_orders_generation+1,updated_at=$1
                   WHERE singleton""",
                now,
            )
            exposure = await self._derived_exposure(connection)
            await self._insert_accounting_projection(
                connection,
                accounting=accounting,
                exposure=exposure,
                now=now,
                evidence_hash=f"shadow-submit:{order.local_order_id}",
            )
            await connection.execute(
                """INSERT INTO agent_poly.outbox(event_id,topic,aggregate_id,payload)
                   VALUES($1,'shadow.order.submitted',$2,$3::jsonb)""",
                uuid4(),
                order.local_order_id,
                _json(
                    {
                        "platform_order_id": platform_order_id,
                        "shadow_order_id": shadow_order.shadow_order_id,
                        "writer_fence": writer_fence,
                    }
                ),
            )
        return order

    async def commit_shadow_submit_pair(
        self,
        *,
        orders: tuple[ManagedOrder, ManagedOrder],
        shadow_orders: tuple[Any, Any],
        now: Any,
        writer_fence: int,
    ) -> tuple[ManagedOrder, ManagedOrder]:
        now = require_utc(now, field="now")
        if any(
            not self._shadow_submit_shape_valid(order=order, shadow_order=shadow_order)
            for order, shadow_order in zip(orders, shadow_orders, strict=True)
        ):
            raise RuntimeError("SHADOW_SUBMIT_PAIR_INVALID")
        first, second = orders
        if (
            any(order.intent.side is not OrderSide.BUY for order in orders)
            or any(order.intent.lifecycle is not Lifecycle.RUNNING for order in orders)
            or first.intent.strategy_id != second.intent.strategy_id
            or first.intent.condition_id != second.intent.condition_id
            or first.intent.token_id == second.intent.token_id
            or first.intent.quantity != second.intent.quantity
            or first.intent.generations != second.intent.generations
            or len({order.local_order_id for order in orders}) != 2
            or len({order.intent.intent_id for order in orders}) != 2
            or len({order.platform_order_id for order in orders}) != 2
            or len({shadow_order.shadow_order_id for shadow_order in shadow_orders}) != 2
        ):
            raise RuntimeError("SHADOW_SUBMIT_PAIR_INVALID")
        local_ids = [UUID(order.local_order_id) for order in orders]
        intent_ids = [UUID(order.intent.intent_id) for order in orders]
        platform_ids = [str(order.platform_order_id) for order in orders]
        shadow_ids = [shadow_order.shadow_order_id for shadow_order in shadow_orders]

        async with self._pool.acquire() as connection, connection.transaction():
            state = await self._require_shadow_writer(
                connection,
                writer_fence=writer_fence,
            )
            managed_rows = await connection.fetch(
                """SELECT managed.*,strategy.lifecycle
                   FROM agent_poly.orders AS managed
                   JOIN agent_poly.strategies AS strategy USING(strategy_id)
                   WHERE managed.local_order_id=ANY($1::uuid[])
                      OR managed.intent_id=ANY($2::uuid[])
                      OR managed.platform_order_id=ANY($3::text[])
                   FOR UPDATE OF managed""",
                local_ids,
                intent_ids,
                platform_ids,
            )
            shadow_rows = await connection.fetch(
                """SELECT * FROM shadow.orders
                   WHERE shadow_order_id=ANY($1::text[])
                      OR platform_order_id=ANY($2::text[])
                      OR local_order_id=ANY($3::uuid[])
                      OR intent_id=ANY($4::uuid[])
                   FOR UPDATE""",
                shadow_ids,
                platform_ids,
                local_ids,
                intent_ids,
            )
            if managed_rows or shadow_rows:
                managed_by_local = {row["local_order_id"]: row for row in managed_rows}
                shadow_by_platform = {row["platform_order_id"]: row for row in shadow_rows}
                exact = len(managed_rows) == 2 and len(shadow_rows) == 2
                replayed: list[ManagedOrder] = []
                for order, shadow_order in zip(orders, shadow_orders, strict=True):
                    managed_row = managed_by_local.get(UUID(order.local_order_id))
                    shadow_row = shadow_by_platform.get(order.platform_order_id)
                    exact = bool(
                        exact
                        and managed_row is not None
                        and shadow_row is not None
                        and self._managed_identity_matches(managed_row, order)
                        and self._shadow_identity_matches(
                            shadow_row,
                            order=order,
                            shadow_order=shadow_order,
                        )
                        and await self._shadow_submit_replay_complete(
                            connection,
                            managed_row=managed_row,
                            shadow_row=shadow_row,
                        )
                    )
                    if managed_row is not None and shadow_row is not None:
                        replayed.append(self._managed_order_with_shadow(managed_row, shadow_row))
                pair_event_count = await connection.fetchval(
                    """SELECT count(*) FROM agent_poly.outbox
                       WHERE topic='shadow.order_pair.submitted' AND aggregate_id=$1
                         AND payload->'local_order_ids'=$2::jsonb""",
                    first.intent.strategy_id,
                    _json(sorted(map(str, local_ids))),
                )
                if exact and len(replayed) == 2 and pair_event_count == 1:
                    return replayed[0], replayed[1]
                raise RuntimeError("SHADOW_SUBMIT_PAIR_IDEMPOTENCY_CONFLICT")

            await self._require_shadow_buy_gates(
                connection,
                state=state,
                orders=orders,
            )
            generations = first.intent.generations
            if (
                generations.positions != state["positions_generation"]
                or generations.open_orders != state["open_orders_generation"]
                or generations.cash != state["cash_generation"]
            ):
                raise RuntimeError("SNAPSHOT_GENERATION_STALE")
            await connection.execute(
                "LOCK TABLE agent_poly.loss_budget_reservations IN SHARE ROW EXCLUSIVE MODE"
            )
            if await connection.fetchval(
                """SELECT EXISTS(
                     SELECT 1 FROM agent_poly.loss_budget_reservations
                     WHERE intent_id=ANY($1::uuid[])
                   )""",
                intent_ids,
            ):
                raise RuntimeError("SHADOW_SUBMIT_PAIR_IDEMPOTENCY_CONFLICT")
            accounting = await self._latest_accounting_locked(connection)
            reserved = await connection.fetchval(
                """SELECT COALESCE(sum(amount_pusd),0)
                   FROM agent_poly.loss_budget_reservations WHERE state='RESERVED'"""
            )
            required = sum((order.reservation_pusd for order in orders), Decimal("0"))
            if accounting["cash_pusd"] - reserved < required:
                raise RuntimeError("LOSS_BUDGET_RESERVATION_DENIED")

            for order, shadow_order in zip(orders, shadow_orders, strict=True):
                await self._insert_managed_order(connection, order)
                await connection.execute(
                    """INSERT INTO agent_poly.loss_budget_reservations(
                         intent_id,amount_pusd,state,created_at,updated_at
                       ) VALUES($1,$2,'RESERVED',$3,$3)""",
                    UUID(order.intent.intent_id),
                    order.reservation_pusd,
                    now,
                )
                await self._insert_shadow_order(
                    connection,
                    order=order,
                    shadow_order=shadow_order,
                )
                await connection.execute(
                    """INSERT INTO agent_poly.outbox(event_id,topic,aggregate_id,payload)
                       VALUES($1,'shadow.order.submitted',$2,$3::jsonb)""",
                    uuid4(),
                    order.local_order_id,
                    _json(
                        {
                            "platform_order_id": order.platform_order_id,
                            "shadow_order_id": shadow_order.shadow_order_id,
                            "writer_fence": writer_fence,
                            "pair": True,
                        }
                    ),
                )
            await connection.execute(
                """UPDATE agent_poly.runtime_state
                   SET open_orders_generation=open_orders_generation+1,updated_at=$1
                   WHERE singleton""",
                now,
            )
            exposure = await self._derived_exposure(connection)
            await self._insert_accounting_projection(
                connection,
                accounting=accounting,
                exposure=exposure,
                now=now,
                evidence_hash="shadow-submit-pair:" + ":".join(sorted(map(str, local_ids))),
            )
            await connection.execute(
                """INSERT INTO agent_poly.outbox(event_id,topic,aggregate_id,payload)
                   VALUES($1,'shadow.order_pair.submitted',$2,$3::jsonb)""",
                uuid4(),
                first.intent.strategy_id,
                _json(
                    {
                        "local_order_ids": sorted(map(str, local_ids)),
                        "writer_fence": writer_fence,
                    }
                ),
            )
        return orders

    async def commit_shadow_cancel(
        self,
        *,
        order: ManagedOrder,
        shadow_order: Any,
        now: Any,
        writer_fence: int,
    ) -> ManagedOrder:
        now = require_utc(now, field="now")
        if (
            order.status is not OrderStatus.CANCELLED
            or order.platform_order_id is None
            or order.reservation_pusd != 0
            or shadow_order.state != "CANCELLED"
            or shadow_order.platform_order_id != order.platform_order_id
            or shadow_order.intent != order.intent
        ):
            raise RuntimeError("SHADOW_CANCEL_INVALID")
        local_order_id = UUID(order.local_order_id)
        intent_id = UUID(order.intent.intent_id)

        async with self._pool.acquire() as connection, connection.transaction():
            await self._require_shadow_writer(
                connection,
                writer_fence=writer_fence,
            )
            managed_rows = await connection.fetch(
                """SELECT managed.*,strategy.lifecycle
                   FROM agent_poly.orders AS managed
                   JOIN agent_poly.strategies AS strategy USING(strategy_id)
                   WHERE managed.local_order_id=$1 OR managed.intent_id=$2
                      OR managed.platform_order_id=$3
                   FOR UPDATE OF managed""",
                local_order_id,
                intent_id,
                order.platform_order_id,
            )
            shadow_rows = await connection.fetch(
                """SELECT * FROM shadow.orders
                   WHERE shadow_order_id=$1 OR platform_order_id=$2
                      OR local_order_id=$3 OR intent_id=$4
                   FOR UPDATE""",
                shadow_order.shadow_order_id,
                order.platform_order_id,
                local_order_id,
                intent_id,
            )
            if len(managed_rows) != 1 or len(shadow_rows) != 1:
                raise RuntimeError("SHADOW_CANCEL_IDEMPOTENCY_CONFLICT")
            managed_row = managed_rows[0]
            shadow_row = shadow_rows[0]
            if (
                not self._managed_identity_matches(managed_row, order)
                or not self._shadow_identity_matches(
                    shadow_row,
                    order=order,
                    shadow_order=shadow_order,
                )
                or managed_row["filled_quantity"] != order.filled_quantity
                or shadow_row["remaining_quantity"] != shadow_order.remaining_quantity
            ):
                raise RuntimeError("SHADOW_CANCEL_IDEMPOTENCY_CONFLICT")
            if managed_row["status"] == "CANCELLED" and shadow_row["state"] == "CANCELLED":
                if await self._shadow_submit_replay_complete(
                    connection,
                    managed_row=managed_row,
                    shadow_row=shadow_row,
                ):
                    cancel_count = await connection.fetchval(
                        """SELECT count(*) FROM agent_poly.outbox
                           WHERE topic='shadow.order.cancelled' AND aggregate_id=$1""",
                        order.local_order_id,
                    )
                    if cancel_count == 1:
                        return self._managed_order_with_shadow(managed_row, shadow_row)
                raise RuntimeError("SHADOW_CANCEL_AGGREGATE_INCOMPLETE")
            if managed_row["status"] not in {"LIVE", "PARTIAL", "CANCEL_PENDING"} or shadow_row[
                "state"
            ] not in {"LIVE", "PARTIAL"}:
                raise RuntimeError("SHADOW_ORDER_NOT_CANCELLABLE")

            await connection.execute(
                "LOCK TABLE agent_poly.loss_budget_reservations IN SHARE ROW EXCLUSIVE MODE"
            )
            accounting = await self._latest_accounting_locked(connection)
            if managed_row["side"] == "BUY" and managed_row["reserved_loss_pusd"] > 0:
                reservation = await connection.fetchrow(
                    """SELECT amount_pusd,state FROM agent_poly.loss_budget_reservations
                       WHERE intent_id=$1 FOR UPDATE""",
                    intent_id,
                )
                if (
                    reservation is None
                    or reservation["state"] != "RESERVED"
                    or reservation["amount_pusd"] != managed_row["reserved_loss_pusd"]
                ):
                    raise RuntimeError("SHADOW_RESERVATION_MAPPING_CONFLICT")
                await connection.execute(
                    """UPDATE agent_poly.loss_budget_reservations
                       SET state='RELEASED',updated_at=$1 WHERE intent_id=$2""",
                    now,
                    intent_id,
                )
            await connection.execute(
                """UPDATE agent_poly.orders
                   SET status='CANCELLED',reserved_loss_pusd=0,reason=$1,updated_at=$2
                   WHERE local_order_id=$3""",
                order.reason,
                now,
                local_order_id,
            )
            await connection.execute(
                """UPDATE shadow.orders SET state='CANCELLED',updated_at=$1
                   WHERE shadow_order_id=$2""",
                shadow_order.updated_at,
                shadow_order.shadow_order_id,
            )
            await connection.execute(
                """UPDATE agent_poly.runtime_state
                   SET open_orders_generation=open_orders_generation+1,updated_at=$1
                   WHERE singleton""",
                now,
            )
            exposure = await self._derived_exposure(connection)
            await self._insert_accounting_projection(
                connection,
                accounting=accounting,
                exposure=exposure,
                now=now,
                evidence_hash=f"shadow-cancel:{order.local_order_id}",
            )
            await connection.execute(
                """INSERT INTO agent_poly.outbox(event_id,topic,aggregate_id,payload)
                   VALUES($1,'shadow.order.cancelled',$2,$3::jsonb)""",
                uuid4(),
                order.local_order_id,
                _json(
                    {
                        "platform_order_id": order.platform_order_id,
                        "shadow_order_id": shadow_order.shadow_order_id,
                        "writer_fence": writer_fence,
                    }
                ),
            )
        return order

    async def apply_shadow_fill(
        self,
        *,
        order: Any,
        fill: Any,
        book: Any,
        now: Any,
        writer_fence: int,
        sibling_cancellations: tuple[tuple[ManagedOrder, Any], ...] = (),
    ) -> Any | None:
        now = require_utc(now, field="now")
        if (
            fill.quantity <= 0
            or fill.price != order.intent.price
            or fill.filled_at != book.observed_at
            or book.token_id != order.intent.token_id
        ):
            raise RuntimeError("SHADOW_FILL_INVALID")
        async with self._pool.acquire() as connection, connection.transaction():
            await self._require_shadow_writer(
                connection,
                writer_fence=writer_fence,
            )
            payload = {
                "token_id": book.token_id,
                "generation": book.generation,
                "observed_at": book.observed_at.isoformat(),
                "best_bid": None if book.best_bid is None else str(book.best_bid),
                "best_ask": None if book.best_ask is None else str(book.best_ask),
                "bid_quantity": str(book.bid_quantity),
                "ask_quantity": str(book.ask_quantity),
            }
            consumed = await connection.fetchval(
                """INSERT INTO agent_poly.runtime_book_generations(
                   token_id,generation,observed_at,best_bid,best_ask,bid_quantity,
                   ask_quantity,consumed_quantity,payload_sha256)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)
                   ON CONFLICT(token_id,generation) DO NOTHING RETURNING generation""",
                book.token_id,
                book.generation,
                book.observed_at,
                book.best_bid,
                book.best_ask,
                book.bid_quantity,
                book.ask_quantity,
                fill.quantity,
                sha256(_json(payload).encode()).hexdigest(),
            )
            if consumed is None:
                return None
            managed = await connection.fetchrow(
                """SELECT * FROM agent_poly.orders
                   WHERE local_order_id=$1 FOR UPDATE""",
                UUID(order.local_order_id),
            )
            if (
                managed is None
                or not self._managed_identity_matches(managed, order)
                or managed["status"] not in {"LIVE", "PARTIAL"}
                or managed["status"] != order.status.value
                or managed["filled_quantity"] != order.filled_quantity
                or managed["reserved_loss_pusd"] != order.reservation_pusd
                or managed["reason"] != order.reason
                or managed["updated_at"] != order.updated_at
            ):
                raise RuntimeError("SHADOW_MANAGED_ORDER_MAPPING_CONFLICT")
            shadow = await connection.fetchrow(
                "SELECT * FROM shadow.orders WHERE platform_order_id=$1 FOR UPDATE",
                order.platform_order_id,
            )
            if (
                shadow is None
                or shadow["state"] not in {"LIVE", "PARTIAL"}
                or not self._shadow_identity_matches(
                    shadow,
                    order=order,
                    shadow_order=fill,
                )
                or shadow["remaining_quantity"] != order.intent.quantity - order.filled_quantity
            ):
                raise RuntimeError("SHADOW_ORDER_NOT_FILLABLE")
            remaining = Decimal(str(shadow["remaining_quantity"])) - fill.quantity
            if remaining < 0:
                raise RuntimeError("SHADOW_FILL_EXCEEDS_REMAINING")
            validated_siblings: list[tuple[asyncpg.Record, asyncpg.Record, ManagedOrder, Any]] = []
            if order.intent.side is OrderSide.BUY:
                sibling_rows = await connection.fetch(
                    """SELECT * FROM agent_poly.orders
                       WHERE condition_id=$1 AND side='BUY'
                         AND status IN (
                           'PENDING','LIVE','PARTIAL','CANCEL_PENDING','UNKNOWN'
                         )
                         AND local_order_id<>$2
                       FOR UPDATE""",
                    order.intent.condition_id,
                    UUID(order.local_order_id),
                )
                sibling_by_local = {row["local_order_id"]: row for row in sibling_rows}
                provided_by_local = {
                    UUID(projected.local_order_id): (projected, projected_shadow)
                    for projected, projected_shadow in sibling_cancellations
                }
                if len(provided_by_local) != len(sibling_cancellations) or set(
                    provided_by_local
                ) != set(sibling_by_local):
                    raise RuntimeError("SHADOW_BUY_SIBLING_SET_INCOMPLETE")
                for local_order_id, sibling in sibling_by_local.items():
                    projected, projected_shadow = provided_by_local[local_order_id]
                    sibling_shadow = await connection.fetchrow(
                        """SELECT * FROM shadow.orders
                           WHERE local_order_id=$1 FOR UPDATE""",
                        local_order_id,
                    )
                    if (
                        projected.status is not OrderStatus.CANCELLED
                        or projected.reservation_pusd != 0
                        or not self._managed_identity_matches(sibling, projected)
                        or sibling["filled_quantity"] != projected.filled_quantity
                        or projected_shadow.state != "CANCELLED"
                        or sibling_shadow is None
                        or not self._shadow_identity_matches(
                            sibling_shadow,
                            order=projected,
                            shadow_order=projected_shadow,
                        )
                        or sibling_shadow["remaining_quantity"]
                        != projected_shadow.remaining_quantity
                        or sibling_shadow["state"] not in {"LIVE", "PARTIAL"}
                    ):
                        raise RuntimeError("SHADOW_BUY_SIBLING_MAPPING_CONFLICT")
                    validated_siblings.append(
                        (sibling, sibling_shadow, projected, projected_shadow)
                    )
            elif sibling_cancellations:
                raise RuntimeError("SHADOW_SELL_SIBLING_CANCEL_FORBIDDEN")
            filled = order.filled_quantity + fill.quantity
            completed = filled >= order.intent.quantity
            reservation = Decimal("0")
            partial_buy_cancelled = order.intent.side is OrderSide.BUY and not completed
            position = await connection.fetchrow(
                """SELECT * FROM agent_poly.positions
                   WHERE condition_id=$1 AND token_id=$2 FOR UPDATE""",
                order.intent.condition_id,
                order.intent.token_id,
            )
            prior_qty = Decimal("0") if position is None else position["quantity"]
            prior_cost = Decimal("0") if position is None else (position["average_cost_pusd"] or 0)
            quantity = (
                prior_qty + fill.quantity
                if order.intent.side is OrderSide.BUY
                else prior_qty - fill.quantity
            )
            if quantity < 0:
                raise RuntimeError("SHADOW_SELL_EXCEEDS_POSITION")
            average_cost = (
                ((prior_qty * prior_cost) + (fill.quantity * fill.price)) / quantity
                if order.intent.side is OrderSide.BUY and quantity > 0
                else (prior_cost if quantity > 0 else None)
            )
            generations = await connection.fetchrow(
                """UPDATE agent_poly.runtime_state SET
                   positions_generation=positions_generation+1,
                   open_orders_generation=open_orders_generation+1,
                   cash_generation=cash_generation+1,updated_at=$1
                   WHERE singleton RETURNING *""",
                now,
            )
            inserted_fill = await connection.fetchval(
                """INSERT INTO shadow.fills(fill_id,shadow_order_id,quantity,price,filled_at)
                   VALUES($1,$2,$3,$4,$5) ON CONFLICT(fill_id) DO NOTHING
                   RETURNING fill_id""",
                fill.fill_id,
                fill.shadow_order_id,
                fill.quantity,
                fill.price,
                fill.filled_at,
            )
            if inserted_fill is None:
                raise RuntimeError("SHADOW_FILL_IDEMPOTENCY_CONFLICT")
            await connection.execute(
                """UPDATE shadow.orders SET remaining_quantity=$1,state=$2,updated_at=$3
                   WHERE shadow_order_id=$4""",
                remaining,
                "FILLED" if remaining == 0 else "CANCELLED" if partial_buy_cancelled else "PARTIAL",
                fill.filled_at,
                fill.shadow_order_id,
            )
            await connection.execute(
                """UPDATE agent_poly.orders SET filled_quantity=$1,reserved_loss_pusd=$2,
                   status=$3,reason=$4,updated_at=$5 WHERE local_order_id=$6""",
                filled,
                reservation,
                "FILLED" if completed else "CANCELLED" if partial_buy_cancelled else "PARTIAL",
                "BUY_FILL_LIQUIDITY_RETIRED" if partial_buy_cancelled else order.reason,
                now,
                UUID(order.local_order_id),
            )
            await connection.execute(
                """INSERT INTO agent_poly.positions(condition_id,token_id,quantity,
                   average_cost_pusd,generation,observed_at) VALUES($1,$2,$3,$4,$5,$6)
                   ON CONFLICT(condition_id,token_id) DO UPDATE SET quantity=excluded.quantity,
                   average_cost_pusd=excluded.average_cost_pusd,generation=excluded.generation,
                   observed_at=excluded.observed_at""",
                order.intent.condition_id,
                order.intent.token_id,
                quantity,
                average_cost,
                generations["positions_generation"],
                now,
            )
            if order.intent.side is OrderSide.BUY:
                reservation_record_amount = (
                    order.intent.max_loss_pusd
                    if completed
                    else order.intent.price * (order.intent.quantity - filled)
                )
                updated_reservation = await connection.fetchval(
                    """UPDATE agent_poly.loss_budget_reservations SET amount_pusd=$1,
                       state=$2,updated_at=$3 WHERE intent_id=$4 AND state='RESERVED'
                       RETURNING intent_id""",
                    reservation_record_amount,
                    "CONSUMED" if completed else "RELEASED",
                    now,
                    UUID(order.intent.intent_id),
                )
                if updated_reservation is None:
                    raise RuntimeError("SHADOW_RESERVATION_MAPPING_CONFLICT")
                for sibling, _, projected, projected_shadow in validated_siblings:
                    updated_sibling_reservation = await connection.fetchval(
                        """UPDATE agent_poly.loss_budget_reservations
                           SET state='RELEASED',updated_at=$1
                           WHERE intent_id=$2 AND state='RESERVED' AND amount_pusd=$3
                           RETURNING intent_id""",
                        now,
                        sibling["intent_id"],
                        sibling["reserved_loss_pusd"],
                    )
                    if updated_sibling_reservation is None:
                        raise RuntimeError("SHADOW_RESERVATION_MAPPING_CONFLICT")
                    await connection.execute(
                        """UPDATE agent_poly.orders
                           SET status='CANCELLED',reserved_loss_pusd=0,reason=$1,updated_at=$2
                           WHERE local_order_id=$3""",
                        projected.reason,
                        now,
                        sibling["local_order_id"],
                    )
                    await connection.execute(
                        """UPDATE shadow.orders SET state='CANCELLED',updated_at=$1
                           WHERE shadow_order_id=$2""",
                        projected_shadow.updated_at,
                        projected_shadow.shadow_order_id,
                    )
            accounting = await self._latest_accounting_locked(connection)
            cash_delta = fill.price * fill.quantity
            cash = accounting["cash_pusd"] + (
                cash_delta if order.intent.side is OrderSide.SELL else -cash_delta
            )
            realized = (
                (fill.price - prior_cost) * fill.quantity
                if order.intent.side is OrderSide.SELL
                else Decimal("0")
            )
            exposure = await self._derived_exposure(connection)
            position_value = await connection.fetchval(
                """SELECT COALESCE(sum(quantity*COALESCE(average_cost_pusd,0)),0)
                   FROM agent_poly.positions WHERE quantity > 0"""
            )
            evidence = f"shadow-fill:{fill.fill_id}"
            await connection.execute(
                """INSERT INTO agent_poly.accounting_snapshots(snapshot_id,cash_pusd,equity_pusd,
                   intraday_pnl_pusd,total_exposure_pusd,pnl_known,captured_at,evidence_hash)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8)""",
                uuid4(),
                cash,
                cash + position_value,
                accounting["intraday_pnl_pusd"] + realized,
                exposure,
                accounting["pnl_known"],
                self._next_accounting_time(accounting, now),
                evidence,
            )
            await connection.execute(
                """INSERT INTO agent_poly.outbox(event_id,topic,aggregate_id,payload)
                   VALUES($1,'shadow.fill.applied',$2,$3::jsonb)""",
                uuid4(),
                order.local_order_id,
                _json({"fill_id": fill.fill_id, "writer_fence": writer_fence}),
            )
            if partial_buy_cancelled:
                await connection.execute(
                    """INSERT INTO agent_poly.outbox(event_id,topic,aggregate_id,payload)
                       VALUES($1,'shadow.order.cancelled',$2,$3::jsonb)""",
                    uuid4(),
                    order.local_order_id,
                    _json(
                        {
                            "reason": "BUY_FILL_LIQUIDITY_RETIRED",
                            "writer_fence": writer_fence,
                        }
                    ),
                )
            for _, _, projected, projected_shadow in validated_siblings:
                await connection.execute(
                    """INSERT INTO agent_poly.outbox(event_id,topic,aggregate_id,payload)
                       VALUES($1,'shadow.order.cancelled',$2,$3::jsonb)""",
                    uuid4(),
                    projected.local_order_id,
                    _json(
                        {
                            "reason": "SIBLING_BUY_FILL_LIQUIDITY_RETIRED",
                            "shadow_order_id": projected_shadow.shadow_order_id,
                            "writer_fence": writer_fence,
                        }
                    ),
                )
        return order.model_copy(
            update={
                "filled_quantity": filled,
                "reservation_pusd": reservation,
                "status": (
                    OrderStatus.FILLED
                    if completed
                    else OrderStatus.CANCELLED
                    if partial_buy_cancelled
                    else OrderStatus.PARTIAL
                ),
                "updated_at": now,
                "reason": ("BUY_FILL_LIQUIDITY_RETIRED" if partial_buy_cancelled else order.reason),
            }
        )

    async def stop_flat_close_only_strategies(self, *, writer_fence: int, now: Any) -> int:
        now = require_utc(now, field="now")
        async with self._pool.acquire() as connection, connection.transaction():
            await self._require_shadow_writer(connection, writer_fence=writer_fence)
            result = await connection.execute(
                """UPDATE agent_poly.strategies AS strategy
                   SET lifecycle='STOPPED',stopped_at=$1,revision=revision+1,updated_at=$1
                   WHERE lifecycle='CLOSE_ONLY'
                     AND NOT EXISTS(
                       SELECT 1 FROM agent_poly.positions AS position
                       WHERE position.condition_id=strategy.condition_id
                         AND position.quantity>0
                     )
                     AND NOT EXISTS(
                       SELECT 1 FROM agent_poly.orders AS managed
                       WHERE managed.strategy_id=strategy.strategy_id
                         AND managed.status IN (
                           'PENDING','LIVE','PARTIAL','CANCEL_PENDING','UNKNOWN'
                         )
                     )""",
                now,
            )
            return int(result.rsplit(" ", 1)[-1])

    async def reserve(self, intent_id: str, amount: object) -> bool:
        del intent_id, amount
        raise RuntimeError("SHADOW_RESERVATION_ATOMIC_COMMIT_REQUIRED")

    async def release(self, intent_id: str) -> None:
        del intent_id
        raise RuntimeError("SHADOW_RESERVATION_ATOMIC_COMMIT_REQUIRED")

    async def list_managed_orders(self) -> tuple[Any, ...]:
        rows = await self._pool.fetch(
            """
            SELECT orders.*,strategies.lifecycle,shadow_order.intent AS shadow_intent
            FROM agent_poly.orders AS orders
            JOIN agent_poly.strategies AS strategies USING(strategy_id)
            LEFT JOIN shadow.orders AS shadow_order USING(local_order_id)
            ORDER BY orders.created_at,orders.local_order_id
            """
        )
        return tuple(self._managed_order(row) for row in rows)

    async def put_managed_order(self, order: Any) -> None:
        intent = order.intent
        await self._pool.execute(
            """
            INSERT INTO agent_poly.orders(
                local_order_id,intent_id,strategy_id,condition_id,token_id,side,price,quantity,
                filled_quantity,max_loss_pusd,reserved_loss_pusd,status,platform_order_id,
                positions_generation,open_orders_generation,cash_generation,reason,created_at,updated_at
            ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19)
            ON CONFLICT(local_order_id) DO UPDATE SET
                filled_quantity=excluded.filled_quantity,
                reserved_loss_pusd=excluded.reserved_loss_pusd,
                status=excluded.status,
                platform_order_id=excluded.platform_order_id,
                reason=excluded.reason,
                updated_at=excluded.updated_at
            """,
            UUID(order.local_order_id),
            UUID(intent.intent_id),
            UUID(intent.strategy_id),
            intent.condition_id,
            intent.token_id,
            intent.side.value,
            intent.price,
            intent.quantity,
            order.filled_quantity,
            intent.max_loss_pusd,
            order.reservation_pusd,
            order.status.value,
            order.platform_order_id,
            intent.generations.positions,
            intent.generations.open_orders,
            intent.generations.cash,
            order.reason,
            intent.created_at,
            order.updated_at,
        )

    async def set_account_unknown(self, *, reason: str, now: Any, writer_fence: int) -> None:
        now = require_utc(now, field="now")
        async with self._pool.acquire() as connection, connection.transaction():
            # Lock and validate both runtime_state and the lease in one transaction. A worker
            # whose lease was taken over must fail closed before it can write account UNKNOWN.
            await self._require_shadow_writer(connection, writer_fence=writer_fence)
            await connection.execute(
                """
                UPDATE agent_poly.runtime_state
                SET account_state='UNKNOWN',last_error=$1,updated_at=$2
                WHERE singleton
                """,
                reason[:500],
                now,
            )

    @staticmethod
    def _job(row: asyncpg.Record) -> AgentJob:
        return AgentJob(
            job_id=row["job_id"],
            snapshot=FrozenCandidateSnapshot.model_validate(row["snapshot"]),
            snapshot_sha256=row["snapshot_sha256"],
            status=JobStatus(row["status"]),
            requested_by=row["requested_by"],
            idempotency_key=row["idempotency_key"],
            lease_token=row["lease_token"],
            leased_by=row["leased_by"],
            leased_until=row["leased_until"],
            attempt_count=row["attempt_count"],
            hold_reason=row["hold_reason"],
            created_at=row["created_at"],
            completed_at=row["completed_at"],
        )

    @staticmethod
    def _proposal(row: asyncpg.Record) -> AgentProposalRecord:
        proposal = AgentProposalRecord(
            proposal_id=row["proposal_id"],
            job_id=row["job_id"],
            mode=AgentMode(row["mode"]),
            target_condition_ids=tuple(row["target_condition_ids"]),
            relative_weights=tuple(row["relative_weights"]),
            portfolio_rationale=row["portfolio_rationale"],
            confidence=row["confidence"],
            snapshot_sha256=row["snapshot_sha256"],
            model_contract_sha256=row["model_contract_sha256"],
            provider=row["provider"],
            model_name=row["model_name"],
            input_tokens=row["input_tokens"],
            output_tokens=row["output_tokens"],
            estimated_cost_usd=row["estimated_cost_usd"],
            generated_at=row["generated_at"],
            expires_at=row["expires_at"],
            validation_status=row["validation_status"],
            validation_policy_sha256=(
                row["validation_policy_sha256"] if "validation_policy_sha256" in row else None
            ),
            rejection_reasons=tuple(row["rejection_reasons"]),
        )
        if AgentDecision(row["decision"]) != proposal.decision:
            raise ValueError("persisted proposal mode/action binding is invalid")
        return proposal

    @staticmethod
    def _market_snapshot(row: asyncpg.Record) -> FrozenCandidateSnapshot:
        try:
            snapshot = FrozenCandidateSnapshot.model_validate(row["snapshot"])
            if (
                snapshot.snapshot_id != row["snapshot_id"]
                or snapshot.generated_at != row["generated_at"]
                or snapshot.sha256() != row["snapshot_sha256"]
            ):
                raise ValueError("persisted market snapshot metadata does not match payload")
        except (TypeError, ValueError) as exc:
            raise RuntimeError("MARKET_SNAPSHOT_INTEGRITY_ERROR") from exc
        return snapshot

    @staticmethod
    def _market(row: asyncpg.Record) -> MarketCandidate:
        return MarketCandidate(
            condition_id=row["condition_id"],
            question=row["question"],
            token_ids=tuple(row["token_ids"]),
            token_midpoints=tuple(row["token_midpoints"]),
            accepting_orders=row["accepting_orders"],
            closed=row["closed"],
            neg_risk=row["neg_risk"],
            live_sports=row["live_sports"],
            midpoint=row["midpoint"],
            expected_daily_pusd=row["expected_daily_pusd"],
            reward_min_size=(row["reward_min_size"] if "reward_min_size" in row else None),
            reward_max_spread=(row["reward_max_spread"] if "reward_max_spread" in row else None),
            token_best_bids=(
                tuple(row["token_best_bids"])
                if "token_best_bids" in row and row["token_best_bids"] is not None
                else None
            ),
            token_best_asks=(
                tuple(row["token_best_asks"])
                if "token_best_asks" in row and row["token_best_asks"] is not None
                else None
            ),
            token_tick_sizes=(
                tuple(row["token_tick_sizes"])
                if "token_tick_sizes" in row and row["token_tick_sizes"] is not None
                else None
            ),
            minimum_capital_pusd=row["minimum_capital_pusd"],
            competition=row["competition"],
            market_data_at=row["market_data_at"],
            economics_at=row["economics_at"],
            end_at=row["end_at"],
            event_group=row["event_group"],
        )

    @staticmethod
    def _managed_order(row: asyncpg.Record) -> Any:
        from agent_poly.domain.models import ManagedOrder, SnapshotGenerations  # noqa: PLC0415

        intent = (
            OrderIntent.model_validate(row["shadow_intent"])
            if "shadow_intent" in row and row["shadow_intent"] is not None
            else OrderIntent(
                intent_id=str(row["intent_id"]),
                strategy_id=str(row["strategy_id"]),
                condition_id=row["condition_id"],
                token_id=row["token_id"],
                side=row["side"],
                price=row["price"],
                quantity=row["quantity"],
                max_loss_pusd=row["max_loss_pusd"],
                lifecycle=Lifecycle(row["lifecycle"]),
                generations=SnapshotGenerations(
                    positions=row["positions_generation"],
                    open_orders=row["open_orders_generation"],
                    cash=row["cash_generation"],
                ),
                created_at=row["created_at"],
            )
        )
        return ManagedOrder(
            local_order_id=str(row["local_order_id"]),
            intent=intent,
            status=row["status"],
            platform_order_id=row["platform_order_id"],
            filled_quantity=row["filled_quantity"],
            reservation_pusd=row["reserved_loss_pusd"],
            updated_at=row["updated_at"],
            reason=row["reason"],
        )
