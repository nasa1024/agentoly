from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest

from agent_poly.agent.runner import AgentFailure, AgentRunResult
from agent_poly.agent.worker import AgentWorker
from agent_poly.application.records import AgentProposalRecord
from agent_poly.config import Environment, Settings
from agent_poly.domain.enums import AgentDecision
from agent_poly.persistence.memory import InMemoryRepository
from tests.conftest import make_snapshot


class Runner:
    def __init__(self, result: AgentRunResult) -> None:
        self.result = result
        self.calls = 0

    async def run(self, job):
        self.calls += 1
        if self.result.proposal is not None:
            return AgentRunResult(
                proposal=self.result.proposal.model_copy(update={"job_id": job.job_id}),
                failure=None,
            )
        return self.result


def worker_settings() -> Settings:
    return Settings(
        env=Environment.TEST,
        model_provider="openai_compatible",
        model_name="test",
        model_base_url="http://127.0.0.1:9/v1",
    )


@pytest.mark.asyncio
async def test_worker_completes_with_same_lease_token(
    fixed_now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "agent_poly.agent.worker.datetime",
        type("Clock", (), {"now": staticmethod(lambda tz: fixed_now)}),
    )
    repository = InMemoryRepository()
    snapshot = make_snapshot(fixed_now)
    job, _ = await repository.create_agent_job(
        snapshot=snapshot,
        requested_by="test",
        idempotency_key="worker-job-0001",
        now=fixed_now,
        max_jobs_since=fixed_now,
        max_jobs=12,
    )
    proposal = AgentProposalRecord(
        proposal_id=uuid4(),
        job_id=job.job_id,
        decision=AgentDecision.HOLD,
        target_condition_ids=(),
        rationale_by_condition={},
        portfolio_rationale="hold",
        confidence="0",
        risk_notes=(),
        snapshot_sha256=snapshot.sha256(),
        model_contract_sha256="contract",
        provider="fake",
        model_name="fake",
        generated_at=fixed_now,
        expires_at=fixed_now,
    )
    worker = AgentWorker(
        repository=repository,
        runner=Runner(AgentRunResult(proposal=proposal, failure=None)),
        settings=worker_settings(),
        worker_id="worker-1",
    )
    assert await worker.run_once()
    completed = repository.jobs[job.job_id]
    assert completed.status.value == "COMPLETED"
    assert completed.attempt_count == 1


@pytest.mark.asyncio
async def test_worker_failure_is_durable_hold_not_retry(
    fixed_now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "agent_poly.agent.worker.datetime",
        type("Clock", (), {"now": staticmethod(lambda tz: fixed_now)}),
    )
    repository = InMemoryRepository()
    snapshot = make_snapshot(fixed_now)
    job, _ = await repository.create_agent_job(
        snapshot=snapshot,
        requested_by="test",
        idempotency_key="worker-job-0002",
        now=fixed_now,
        max_jobs_since=fixed_now,
        max_jobs=12,
    )
    worker = AgentWorker(
        repository=repository,
        runner=Runner(
            AgentRunResult(proposal=None, failure=AgentFailure(reason="PROVIDER_TIMEOUT"))
        ),
        settings=worker_settings(),
        worker_id="worker-1",
    )
    assert await worker.run_once()
    held = repository.jobs[job.job_id]
    assert held.status.value == "HOLD"
    assert held.hold_reason == "PROVIDER_TIMEOUT"
    assert not await worker.run_once()


@pytest.mark.asyncio
async def test_worker_holds_stale_snapshot_before_model_call(
    fixed_now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = InMemoryRepository()
    snapshot = make_snapshot(fixed_now)
    job, _ = await repository.create_agent_job(
        snapshot=snapshot,
        requested_by="test",
        idempotency_key="worker-job-stale",
        now=fixed_now,
        max_jobs_since=fixed_now,
        max_jobs=12,
    )
    proposal = AgentProposalRecord(
        proposal_id=uuid4(),
        job_id=job.job_id,
        decision=AgentDecision.HOLD,
        target_condition_ids=(),
        rationale_by_condition={},
        portfolio_rationale="must not run",
        confidence="0",
        risk_notes=(),
        snapshot_sha256=snapshot.sha256(),
        model_contract_sha256="contract",
        provider="fake",
        model_name="fake",
        generated_at=fixed_now,
        expires_at=fixed_now,
    )
    runner = Runner(AgentRunResult(proposal=proposal, failure=None))
    monkeypatch.setattr(
        "agent_poly.agent.worker.datetime",
        type("Clock", (), {"now": staticmethod(lambda tz: fixed_now.replace(minute=6))}),
    )
    worker = AgentWorker(
        repository=repository,
        runner=runner,
        settings=worker_settings(),
        worker_id="worker-1",
    )

    assert await worker.run_once()
    held = repository.jobs[job.job_id]
    assert held.status.value == "HOLD"
    assert held.hold_reason == "SNAPSHOT_STALE_PRE_MODEL"
    assert runner.calls == 0
