from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status

from agent_poly.api.auth import MutationIdentity, require_mutation_identity
from agent_poly.api.dependencies import get_repository, get_settings
from agent_poly.api.encoding import public_json
from agent_poly.api.idempotency import execute_idempotent
from agent_poly.api.schemas import AgentRunRequest, KillSwitchRequest, StrategyLifecycleRequest
from agent_poly.application.records import IdempotentResponse
from agent_poly.config import Settings
from agent_poly.persistence.protocols import ControlRepository

router = APIRouter(tags=["control"])


@router.post("/agent/run", status_code=status.HTTP_202_ACCEPTED)
async def queue_agent_run(
    payload: AgentRunRequest,
    response: Response,
    identity: MutationIdentity = Depends(require_mutation_identity),
    repository: ControlRepository = Depends(get_repository),
    settings: Settings = Depends(get_settings),
) -> dict:
    now = datetime.now(UTC)
    snapshot = await repository.get_latest_snapshot()
    if snapshot is None:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="CANDIDATE_SNAPSHOT_UNAVAILABLE")

    async def operation() -> IdempotentResponse:
        try:
            job, created = await repository.create_agent_job(
                snapshot=snapshot,
                requested_by=identity.actor,
                idempotency_key=identity.idempotency_key,
                now=now,
                max_jobs_since=now - timedelta(hours=24),
                max_jobs=settings.agent_max_jobs_24h,
            )
        except RuntimeError as exc:
            if str(exc) == "AGENT_JOB_BUDGET_EXHAUSTED":
                return IdempotentResponse(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    body={"error": "AGENT_JOB_BUDGET_EXHAUSTED"},
                )
            raise
        await repository.append_audit(
            actor=identity.actor,
            action="agent.job.queue",
            entity_type="agent_job",
            entity_id=str(job.job_id),
            result="SUCCESS",
            request_id=identity.request_id,
            details={"created": created, "snapshot_sha256": job.snapshot_sha256},
            now=now,
        )
        return IdempotentResponse(
            status_code=status.HTTP_202_ACCEPTED,
            body={"job": public_json(job), "created": created},
        )

    result = await execute_idempotent(
        repository=repository,
        scope="agent.run",
        key=identity.idempotency_key,
        request_body=payload.model_dump(mode="json"),
        now=now,
        operation=operation,
    )
    response.status_code = result.status_code
    return result.body


@router.post("/strategies/{strategy_id}/lifecycle")
async def strategy_lifecycle(
    strategy_id: UUID,
    payload: StrategyLifecycleRequest,
    response: Response,
    identity: MutationIdentity = Depends(require_mutation_identity),
    repository: ControlRepository = Depends(get_repository),
) -> dict:
    now = datetime.now(UTC)

    async def operation() -> IdempotentResponse:
        changed = await repository.set_strategy_lifecycle(
            strategy_id=strategy_id,
            lifecycle=payload.action.upper(),
            expected_revision=payload.expected_revision,
            now=now,
        )
        result = "SUCCESS" if changed else "DENIED"
        await repository.append_audit(
            actor=identity.actor,
            action="strategy.lifecycle",
            entity_type="strategy",
            entity_id=str(strategy_id),
            result=result,
            request_id=identity.request_id,
            details={"action": payload.action, "expected_revision": payload.expected_revision},
            now=now,
        )
        return IdempotentResponse(
            status_code=status.HTTP_200_OK if changed else status.HTTP_409_CONFLICT,
            body={"changed": changed, "error": None if changed else "REVISION_OR_STATE_CONFLICT"},
        )

    result = await execute_idempotent(
        repository=repository,
        scope=f"strategy.lifecycle:{strategy_id}",
        key=identity.idempotency_key,
        request_body=payload.model_dump(mode="json"),
        now=now,
        operation=operation,
    )
    response.status_code = result.status_code
    return result.body


@router.post("/risk/kill-switch")
async def mutate_kill_switch(
    payload: KillSwitchRequest,
    response: Response,
    identity: MutationIdentity = Depends(require_mutation_identity),
    repository: ControlRepository = Depends(get_repository),
) -> dict:
    expected_confirmation = (
        "ENGAGE KILL SWITCH" if payload.action == "engage" else "CLEAR KILL SWITCH"
    )
    if payload.confirmation != expected_confirmation:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="CONFIRMATION_MISMATCH")
    now = datetime.now(UTC)

    async def operation() -> IdempotentResponse:
        if payload.action == "clear":
            clearable, blockers = await repository.can_clear_kill_switch()
            if not clearable:
                await repository.append_audit(
                    actor=identity.actor,
                    action="risk.kill_switch.clear",
                    entity_type="kill_switch",
                    entity_id="singleton",
                    result="DENIED",
                    request_id=identity.request_id,
                    details={"blockers": blockers},
                    now=now,
                )
                return IdempotentResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    body={"changed": False, "blockers": list(blockers)},
                )
        state = await repository.set_kill_switch(
            engaged=payload.action == "engage",
            expected_revision=payload.expected_revision,
            reason=payload.reason,
            actor=identity.actor,
            now=now,
        )
        changed = state is not None
        await repository.append_audit(
            actor=identity.actor,
            action=f"risk.kill_switch.{payload.action}",
            entity_type="kill_switch",
            entity_id="singleton",
            result="SUCCESS" if changed else "DENIED",
            request_id=identity.request_id,
            details={"expected_revision": payload.expected_revision},
            now=now,
        )
        return IdempotentResponse(
            status_code=status.HTTP_200_OK if changed else status.HTTP_409_CONFLICT,
            body={
                "changed": changed,
                "state": None if state is None else public_json(state),
                "error": None if changed else "REVISION_CONFLICT",
            },
        )

    result = await execute_idempotent(
        repository=repository,
        scope="risk.kill_switch",
        key=identity.idempotency_key,
        request_body=payload.model_dump(mode="json"),
        now=now,
        operation=operation,
    )
    response.status_code = result.status_code
    return result.body
