from __future__ import annotations

import json
from datetime import date, datetime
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
from agent_poly.domain.enums import AgentDecision, AgentMode, IntentStatus, JobStatus, Lifecycle
from agent_poly.domain.models import (
    FrozenCandidateSnapshot,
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
        snapshot_id = await self._pool.fetchval(
            """SELECT source_snapshot_id FROM agent_poly.markets
               ORDER BY updated_at DESC,condition_id LIMIT 1"""
        )
        if snapshot_id is None:
            return None
        rows = await self._pool.fetch(
            """SELECT * FROM agent_poly.markets WHERE source_snapshot_id=$1
               ORDER BY expected_daily_pusd DESC,condition_id LIMIT 20""",
            snapshot_id,
        )
        if not rows:
            return None
        candidates = tuple(self._market(row) for row in rows)
        return FrozenCandidateSnapshot(
            snapshot_id=snapshot_id,
            generated_at=max(item.market_data_at for item in candidates),
            candidates=candidates,
        )

    async def list_markets(self, *, limit: int = 100) -> list[MarketCandidate]:
        rows = await self._pool.fetch(
            "SELECT * FROM agent_poly.markets ORDER BY expected_daily_pusd DESC LIMIT $1", limit
        )
        return [self._market(row) for row in rows]

    async def replace_markets(self, *, snapshot: FrozenCandidateSnapshot) -> None:
        async with self._pool.acquire() as connection, connection.transaction():
            await connection.executemany(
                """
                INSERT INTO agent_poly.markets(
                    condition_id,question,token_ids,token_midpoints,accepting_orders,closed,neg_risk,live_sports,
                    midpoint,expected_daily_pusd,minimum_capital_pusd,competition,event_group,
                    market_data_at,economics_at,end_at,source_snapshot_id
                ) VALUES($1,$2,$3::jsonb,$4::jsonb,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17)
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
            "SELECT * FROM agent_poly.accounting_snapshots ORDER BY captured_at DESC LIMIT 1"
        )
        return {
            "available": row is not None,
            "snapshot": None if row is None else dict(row),
        }

    async def initialize_shadow_accounting(self, *, initial_cash_pusd: object, now: Any) -> None:
        now = require_utc(now, field="now")
        exists = await self._pool.fetchval(
            "SELECT EXISTS(SELECT 1 FROM agent_poly.accounting_snapshots)"
        )
        if exists:
            return
        await self._pool.execute(
            """
            INSERT INTO agent_poly.accounting_snapshots(
                snapshot_id,cash_pusd,equity_pusd,intraday_pnl_pusd,total_exposure_pusd,
                pnl_known,captured_at,evidence_hash
            ) VALUES($1,$2,$2,0,0,true,$3,$4)
            ON CONFLICT DO NOTHING
            """,
            uuid4(),
            initial_cash_pusd,
            now,
            f"shadow-opening-boundary:{now.isoformat()}:{initial_cash_pusd}",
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
            ORDER BY captured_at DESC LIMIT 1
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
        row = await self._pool.fetchrow(
            """
            INSERT INTO agent_poly.writer_leases(lease_name,holder_id,fence_token,leased_until)
            VALUES($1,$2,1,$3::timestamptz + ($4 * interval '1 second'))
            ON CONFLICT(lease_name) DO UPDATE SET
                holder_id=excluded.holder_id,
                fence_token=agent_poly.writer_leases.fence_token+1,
                leased_until=excluded.leased_until,
                updated_at=clock_timestamp()
            WHERE agent_poly.writer_leases.leased_until < $3
               OR agent_poly.writer_leases.holder_id=$2
            RETURNING fence_token
            """,
            lease_name,
            holder_id,
            now,
            lease_seconds,
        )
        return None if row is None else int(row["fence_token"])

    async def renew_writer_lease(
        self,
        *,
        lease_name: str,
        holder_id: str,
        fence_token: int,
        now: Any,
        lease_seconds: int,
    ) -> bool:
        changed = await self._pool.fetchval(
            """
            UPDATE agent_poly.writer_leases
            SET leased_until=$4::timestamptz + ($5 * interval '1 second'),
                updated_at=clock_timestamp()
            WHERE lease_name=$1 AND holder_id=$2 AND fence_token=$3 AND leased_until >= $4
            RETURNING fence_token
            """,
            lease_name,
            holder_id,
            fence_token,
            require_utc(now, field="now"),
            lease_seconds,
        )
        return changed is not None

    async def heartbeat_runtime(
        self, *, holder_id: str, fence_token: int, now: Any, last_error: str | None
    ) -> bool:
        changed = await self._pool.fetchval(
            """
            UPDATE agent_poly.runtime_state SET heartbeat_at=$1,writer_fence=$2,last_error=$3,
                started_at=COALESCE(started_at,$1),updated_at=$1
            WHERE singleton AND EXISTS(
                SELECT 1 FROM agent_poly.writer_leases
                WHERE lease_name='runtime-writer'
                  AND holder_id=$4
                  AND fence_token=$2
                  AND leased_until >= $1
            ) RETURNING writer_fence
            """,
            require_utc(now, field="now"),
            fence_token,
            last_error,
            holder_id,
        )
        return changed is not None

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

    async def put_shadow_order(self, order: Any) -> None:
        await self._pool.execute(
            """
            INSERT INTO shadow.orders(
                shadow_order_id,platform_order_id,local_order_id,intent,condition_id,token_id,
                side,price,quantity,remaining_quantity,state,created_at,updated_at
            ) VALUES($1,$2,$3,$4::jsonb,$5,$6,$7,$8,$9,$10,$11,$12,$13)
            ON CONFLICT(shadow_order_id) DO UPDATE SET
                remaining_quantity=excluded.remaining_quantity,
                state=excluded.state,
                updated_at=excluded.updated_at
            """,
            order.shadow_order_id,
            order.platform_order_id,
            order.intent.intent_id,
            order.intent.model_dump_json(),
            order.intent.condition_id,
            order.intent.token_id,
            order.intent.side.value,
            order.intent.price,
            order.intent.quantity,
            order.remaining_quantity,
            order.state,
            order.created_at,
            order.updated_at,
        )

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
        await self._pool.execute(
            """
            INSERT INTO shadow.fills(fill_id,shadow_order_id,quantity,price,filled_at)
            VALUES($1,$2,$3,$4,$5) ON CONFLICT(fill_id) DO NOTHING
            """,
            fill.fill_id,
            fill.shadow_order_id,
            fill.quantity,
            fill.price,
            fill.filled_at,
        )

    async def apply_shadow_fill(
        self,
        *,
        order: Any,
        fill: Any,
        book: Any,
        now: Any,
        writer_fence: int,
    ) -> Any | None:
        from agent_poly.domain.enums import OrderSide, OrderStatus  # noqa: PLC0415

        now = require_utc(now, field="now")
        async with self._pool.acquire() as connection, connection.transaction():
            state = await connection.fetchrow(
                "SELECT * FROM agent_poly.runtime_state WHERE singleton FOR UPDATE"
            )
            if state is None or int(state["writer_fence"]) != writer_fence:
                raise RuntimeError("RUNTIME_WRITER_FENCE_LOST")
            lease_valid = await connection.fetchval(
                """SELECT EXISTS(
                   SELECT 1 FROM agent_poly.writer_leases
                   WHERE lease_name='runtime-writer' AND fence_token=$1
                     AND leased_until >= $2
                   )""",
                writer_fence,
                now,
            )
            if not lease_valid:
                raise RuntimeError("RUNTIME_WRITER_FENCE_LOST")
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
            shadow = await connection.fetchrow(
                "SELECT * FROM shadow.orders WHERE platform_order_id=$1 FOR UPDATE",
                order.platform_order_id,
            )
            if shadow is None or shadow["state"] not in {"LIVE", "PARTIAL"}:
                raise RuntimeError("SHADOW_ORDER_NOT_FILLABLE")
            remaining = Decimal(str(shadow["remaining_quantity"])) - fill.quantity
            if remaining < 0:
                raise RuntimeError("SHADOW_FILL_EXCEEDS_REMAINING")
            filled = order.filled_quantity + fill.quantity
            completed = filled >= order.intent.quantity
            reservation = (
                Decimal("0")
                if completed or order.intent.side is OrderSide.SELL
                else order.intent.price * (order.intent.quantity - filled)
            )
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
            await connection.execute(
                """INSERT INTO shadow.fills(fill_id,shadow_order_id,quantity,price,filled_at)
                   VALUES($1,$2,$3,$4,$5) ON CONFLICT(fill_id) DO NOTHING""",
                fill.fill_id,
                fill.shadow_order_id,
                fill.quantity,
                fill.price,
                fill.filled_at,
            )
            await connection.execute(
                """UPDATE shadow.orders SET remaining_quantity=$1,state=$2,updated_at=$3
                   WHERE shadow_order_id=$4""",
                remaining,
                "FILLED" if remaining == 0 else "PARTIAL",
                fill.filled_at,
                fill.shadow_order_id,
            )
            await connection.execute(
                """UPDATE agent_poly.orders SET filled_quantity=$1,reserved_loss_pusd=$2,
                   status=$3,updated_at=$4 WHERE local_order_id=$5""",
                filled,
                reservation,
                "FILLED" if completed else "PARTIAL",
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
                reservation_record_amount = order.intent.max_loss_pusd if completed else reservation
                await connection.execute(
                    """UPDATE agent_poly.loss_budget_reservations SET amount_pusd=$1,
                       state=$2,updated_at=$3 WHERE intent_id=$4""",
                    reservation_record_amount,
                    "CONSUMED" if completed else "RESERVED",
                    now,
                    UUID(order.intent.intent_id),
                )
            accounting = await connection.fetchrow(
                """SELECT * FROM agent_poly.accounting_snapshots
                   ORDER BY captured_at DESC LIMIT 1 FOR UPDATE"""
            )
            if accounting is None or accounting["cash_pusd"] is None:
                raise RuntimeError("ACCOUNTING_EVIDENCE_MISSING")
            cash_delta = fill.price * fill.quantity
            cash = accounting["cash_pusd"] + (
                cash_delta if order.intent.side is OrderSide.SELL else -cash_delta
            )
            realized = (
                (fill.price - prior_cost) * fill.quantity
                if order.intent.side is OrderSide.SELL
                else Decimal("0")
            )
            exposure = await connection.fetchval(
                """SELECT COALESCE(sum(amount_pusd),0) FROM
                   agent_poly.loss_budget_reservations WHERE state='RESERVED'"""
            )
            position_value = await connection.fetchval(
                """SELECT COALESCE(sum(quantity*COALESCE(average_cost_pusd,0)),0)
                   FROM agent_poly.positions"""
            )
            evidence = f"shadow-fill:{fill.fill_id}"
            await connection.execute(
                """INSERT INTO agent_poly.accounting_snapshots(snapshot_id,cash_pusd,equity_pusd,
                   intraday_pnl_pusd,total_exposure_pusd,pnl_known,captured_at,evidence_hash)
                   VALUES($1,$2,$3,$4,$5,true,$6,$7)""",
                uuid4(),
                cash,
                cash + position_value,
                accounting["intraday_pnl_pusd"] + realized,
                exposure,
                now,
                evidence,
            )
            await connection.execute(
                """INSERT INTO agent_poly.outbox(event_id,topic,aggregate_id,payload)
                   VALUES($1,'shadow.fill.applied',$2,$3::jsonb)""",
                uuid4(),
                order.local_order_id,
                _json({"fill_id": fill.fill_id, "writer_fence": writer_fence}),
            )
        return order.model_copy(
            update={
                "filled_quantity": filled,
                "reservation_pusd": reservation,
                "status": OrderStatus.FILLED if completed else OrderStatus.PARTIAL,
                "updated_at": now,
            }
        )

    async def stop_flat_close_only_strategies(self, *, writer_fence: int, now: Any) -> int:
        result = await self._pool.execute(
            """UPDATE agent_poly.strategies AS strategy
               SET lifecycle='STOPPED',stopped_at=$2,revision=revision+1,updated_at=$2
               WHERE lifecycle='CLOSE_ONLY'
                 AND EXISTS(
                   SELECT 1 FROM agent_poly.runtime_state AS runtime
                   JOIN agent_poly.writer_leases AS lease
                     ON lease.lease_name='runtime-writer'
                   WHERE runtime.singleton AND runtime.writer_fence=$1
                     AND lease.fence_token=$1 AND lease.leased_until >= $2
                 )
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
            writer_fence,
            require_utc(now, field="now"),
        )
        return int(result.rsplit(" ", 1)[-1])

    async def reserve(self, intent_id: str, amount: object) -> bool:
        intent_uuid = UUID(intent_id)
        async with self._pool.acquire() as connection, connection.transaction():
            existing = await connection.fetchval(
                "SELECT state FROM agent_poly.loss_budget_reservations WHERE intent_id=$1",
                intent_uuid,
            )
            if existing is not None:
                return existing == "RESERVED"
            accounting = await connection.fetchrow(
                """
                SELECT cash_pusd FROM agent_poly.accounting_snapshots
                WHERE pnl_known ORDER BY captured_at DESC LIMIT 1
                """
            )
            if accounting is None or accounting["cash_pusd"] is None:
                return False
            reserved = await connection.fetchval(
                """
                SELECT COALESCE(sum(amount_pusd),0) FROM agent_poly.loss_budget_reservations
                WHERE state='RESERVED'
                """
            )
            if accounting["cash_pusd"] - reserved < amount:
                return False
            await connection.execute(
                """
                INSERT INTO agent_poly.loss_budget_reservations(intent_id,amount_pusd,state)
                VALUES($1,$2,'RESERVED')
                """,
                intent_uuid,
                amount,
            )
            return True

    async def release(self, intent_id: str) -> None:
        await self._pool.execute(
            """
            UPDATE agent_poly.loss_budget_reservations
            SET state='RELEASED',updated_at=clock_timestamp()
            WHERE intent_id=$1 AND state='RESERVED'
            """,
            UUID(intent_id),
        )

    async def list_managed_orders(self) -> tuple[Any, ...]:
        rows = await self._pool.fetch(
            """
            SELECT orders.*,strategies.lifecycle
            FROM agent_poly.orders AS orders
            JOIN agent_poly.strategies AS strategies USING(strategy_id)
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

    async def set_account_unknown(self, *, reason: str, now: Any) -> None:
        await self._pool.execute(
            """
            UPDATE agent_poly.runtime_state
            SET account_state='UNKNOWN',last_error=$1,updated_at=$2
            WHERE singleton
            """,
            reason[:500],
            require_utc(now, field="now"),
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

        intent = OrderIntent(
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
