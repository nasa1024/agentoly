from __future__ import annotations

import asyncio
import logging
import os
import signal
from datetime import UTC, datetime, timedelta

from agent_poly.agent.model_factory import ModelFactory
from agent_poly.agent.runner import AgentRunner
from agent_poly.config import Settings, get_settings
from agent_poly.persistence.postgres import PostgresRepository
from agent_poly.persistence.protocols import WorkerRepository

LOGGER = logging.getLogger("agent_poly.worker")


class AgentWorker:
    def __init__(
        self,
        *,
        repository: WorkerRepository,
        runner: AgentRunner,
        settings: Settings,
        worker_id: str,
    ) -> None:
        self._repository = repository
        self._runner = runner
        self._settings = settings
        self._worker_id = worker_id

    async def run_once(self) -> bool:
        now = datetime.now(UTC)
        cooldown = await self._repository.provider_cooldown_until(
            provider=self._settings.model_provider,
            model_name=self._settings.model_name,
        )
        if cooldown and cooldown > now:
            return False
        job = await self._repository.claim_agent_job(
            worker_id=self._worker_id,
            now=now,
            lease_seconds=self._settings.worker_lease_seconds,
        )
        if job is None:
            return False
        if job.lease_token is None:
            raise RuntimeError("claimed AgentJob has no lease token")
        if now - job.snapshot.generated_at > timedelta(
            seconds=self._settings.candidate_max_age_seconds
        ):
            completed = await self._repository.hold_agent_job(
                job_id=job.job_id,
                lease_token=job.lease_token,
                reason="SNAPSHOT_STALE_PRE_MODEL",
                now=now,
            )
            if not completed:
                raise RuntimeError("AGENT_JOB_LEASE_LOST")
            return True
        result = await self._runner.run(job)
        finished = datetime.now(UTC)
        if result.failure is not None:
            if result.failure.cooldown_until is not None:
                await self._repository.set_provider_cooldown(
                    provider=self._settings.model_provider,
                    model_name=self._settings.model_name,
                    cooldown_until=result.failure.cooldown_until,
                    reason=result.failure.reason,
                )
            completed = await self._repository.hold_agent_job(
                job_id=job.job_id,
                lease_token=job.lease_token,
                reason=result.failure.reason,
                now=finished,
            )
        else:
            assert result.proposal is not None
            completed = await self._repository.complete_agent_job(
                job_id=job.job_id,
                lease_token=job.lease_token,
                proposal=result.proposal,
                now=finished,
            )
        if not completed:
            raise RuntimeError("AGENT_JOB_LEASE_LOST")
        return True


async def worker_loop(settings: Settings) -> None:
    if not settings.agent_enabled:
        raise RuntimeError("agent worker is disabled; configure an explicit model contract")
    repository = await PostgresRepository.connect(settings.resolved_database_url())
    model = ModelFactory.create(settings)
    runner = AgentRunner(settings=settings, model=model)
    worker = AgentWorker(
        repository=repository,
        runner=runner,
        settings=settings,
        worker_id=f"agent-worker:{os.getpid()}",
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        while not stop.is_set():
            worked = await worker.run_once()
            if not worked:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=2)
                except TimeoutError:
                    pass
    finally:
        await repository.close()


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(worker_loop(get_settings()))
