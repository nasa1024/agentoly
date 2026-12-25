from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from agent_poly.application.proposal_compiler import ProposalCompiler
from agent_poly.config import Settings
from agent_poly.domain.enums import Lifecycle
from agent_poly.domain.models import FrozenCandidateSnapshot, MarketCandidate
from agent_poly.domain.policy import RotationPolicyV1, SignedRotationPolicy
from agent_poly.domain.rotation import RotationValidator
from agent_poly.persistence.protocols import RuntimeRepository
from agent_poly.runtime.execution import ShadowExecutionService

LOGGER = logging.getLogger("agent_poly.runtime")


class _ScanRetryBackoff(RuntimeError):
    """Expected fail-closed throttle after a due public scan failed."""


class MarketScanner(Protocol):
    async def scan(
        self,
        *,
        now: datetime | None = None,
        policy: RotationPolicyV1 | None = None,
        pinned_condition_ids: tuple[str, ...] = (),
    ) -> FrozenCandidateSnapshot: ...


class RuntimeService:
    def __init__(
        self,
        *,
        repository: RuntimeRepository,
        scanner: MarketScanner,
        settings: Settings,
        public_key: Ed25519PublicKey,
        holder_id: str | None = None,
    ) -> None:
        self._repository = repository
        self._scanner = scanner
        self._settings = settings
        self._public_key = public_key
        self._holder_id = holder_id or f"runtime:{os.getpid()}"
        self._fence_token: int | None = None
        # Successful scans retain the normal cadence independently from failed attempts. A failed
        # due scan stays unhealthy while retries are throttled by the bounded failure counter.
        self._last_scan_success: datetime | None = None
        self._last_scan_attempt: datetime | None = None
        self._scan_failure_count = 0
        self._last_job: datetime | None = None
        self._compiler = ProposalCompiler(
            repository=repository,
            settings=settings,
            public_key=public_key,
        )
        self._execution = ShadowExecutionService(
            repository=repository,
            settings=settings,
            book_source=scanner if hasattr(scanner, "observe_book") else None,
        )

    async def install_policy_file(self, path: Path) -> None:
        payload = json.loads(path.read_text(encoding="utf-8"))  # noqa: ASYNC240
        signed = SignedRotationPolicy.model_validate(payload)
        valid = signed.verify(self._public_key)
        if not valid:
            raise RuntimeError("ROTATION_POLICY_SIGNATURE_INVALID")
        await self._repository.install_policy(signed_policy=signed, signature_valid=True)

    async def acquire(self, *, now: datetime) -> None:
        fence = await self._repository.acquire_writer_lease(
            lease_name="runtime-writer",
            holder_id=self._holder_id,
            now=now,
            lease_seconds=self._settings.writer_lease_seconds,
        )
        if fence is None:
            raise RuntimeError("RUNTIME_WRITER_LEASE_UNAVAILABLE")
        self._fence_token = fence
        latest_snapshot = await self._repository.get_latest_snapshot()
        if (
            latest_snapshot is not None
            and latest_snapshot.generated_at <= now
            and (
                self._last_scan_success is None
                or latest_snapshot.generated_at > self._last_scan_success
            )
        ):
            # Preserve the successful full-scan cadence across ordinary process restarts. The
            # immutable payload, rather than the mutable markets projection, is the authority.
            self._last_scan_success = latest_snapshot.generated_at
        runtime = await self._repository.read_runtime_state()
        previous_error = str(runtime.get("last_error") or "")
        if "PUBLIC_SCAN" in previous_error:
            # Failure counters are process-local, but a restart must not bypass even the first
            # bounded retry delay and immediately recreate the same upstream request storm.
            self._last_scan_attempt = now
            self._scan_failure_count = max(1, self._scan_failure_count)

    async def tick(self, *, now: datetime) -> None:
        if self._fence_token is None:
            raise RuntimeError("RUNTIME_WRITER_NOT_ACQUIRED")
        await self._renew_writer_or_raise(now=now)
        errors: list[str] = []
        try:
            await self._scan_if_due(now)
            await self._queue_job_if_due(now)
            await self._compiler.compile_once(now=now)
            intent = await self._repository.latest_pending_intent()
            policy = await self._repository.active_policy(now=now)
            if intent is not None and policy is not None:
                # The control-plane steps above are short database operations, but applying a
                # lifecycle mutation still gets a fresh lease barrier of its own.
                await self._renew_writer_or_raise(now=now)
                await self._repository.apply_rotation_intent(
                    intent_id=intent.intent_id,
                    base_capital_pusd=policy.policy.base_capital_pusd,
                    now=now,
                )
        except _ScanRetryBackoff as exc:
            errors.append(f"{type(exc).__name__}:{str(exc)[:430]}:CONTROL_PLANE")
            LOGGER.debug("public scan retry remains in bounded backoff")
        except Exception as exc:
            if str(exc) == "RUNTIME_WRITER_FENCE_LOST":
                raise
            errors.append(f"{type(exc).__name__}:{str(exc)[:430]}:CONTROL_PLANE")
            LOGGER.exception(
                "runtime control-plane step failed; continuing deterministic reconcile"
            )

        # Scanner/Agent/compiler failures must never prevent the deterministic order boundary from
        # cancelling stale or unsafe liquidity. Resolve the active signed policy independently and
        # pass this tick's control-plane health into reconcile so it cannot place a new BUY before
        # the final heartbeat persists the error.
        try:
            policy = await self._repository.active_policy(now=now)
            if policy is not None:
                await self._execution.reconcile(
                    policy=policy.policy,
                    now=now,
                    current_error="|".join(errors) if errors else None,
                    writer_barrier=self._renew_writer_or_raise,
                )
        except Exception as exc:
            if str(exc) == "RUNTIME_WRITER_FENCE_LOST":
                raise
            errors.append(f"{type(exc).__name__}:{str(exc)[:440]}:EXECUTION")
            LOGGER.exception("runtime deterministic reconcile failed")
        heartbeated = await self._repository.heartbeat_runtime(
            holder_id=self._holder_id,
            fence_token=self._fence_token,
            now=now,
            last_error="|".join(errors)[:500] if errors else None,
        )
        if not heartbeated:
            raise RuntimeError("RUNTIME_FINAL_MUTATION_BARRIER_FAILED")

    async def _renew_writer_or_raise(self, *, now: datetime) -> None:
        if self._fence_token is None:
            raise RuntimeError("RUNTIME_WRITER_NOT_ACQUIRED")
        renewed = await self._repository.renew_writer_lease(
            lease_name="runtime-writer",
            holder_id=self._holder_id,
            fence_token=self._fence_token,
            now=now,
            lease_seconds=self._settings.writer_lease_seconds,
        )
        if not renewed:
            raise RuntimeError("RUNTIME_WRITER_FENCE_LOST")

    async def _scan_if_due(self, now: datetime) -> None:
        due = self._last_scan_success is None or now - self._last_scan_success >= timedelta(
            seconds=self._settings.market_scan_interval_seconds
        )
        if not due:
            return
        if self._scan_failure_count and self._last_scan_attempt is not None:
            retry_delay = timedelta(seconds=self._scan_retry_delay_seconds())
            if now - self._last_scan_attempt < retry_delay:
                # Keep the current tick fail-closed without issuing another public scan. Raising
                # preserves the previous control-plane health semantics: reconcile may cancel, but
                # it cannot silently restore BUY liquidity while the due scan remains unresolved.
                raise _ScanRetryBackoff("PUBLIC_SCAN_RETRY_BACKOFF")

        self._last_scan_attempt = now
        try:
            signed_policy = await self._repository.active_policy(now=now)
            strategies = await self._repository.list_strategy_states()
            pinned_condition_ids = tuple(
                strategy.condition_id
                for strategy in strategies
                if strategy.lifecycle is not Lifecycle.STOPPED
            )
            if (
                signed_policy
                and len(pinned_condition_ids) > signed_policy.policy.max_active_markets
            ):
                raise RuntimeError("CURRENT_STRATEGY_COUNT_EXCEEDED")
            # A complete public scan can otherwise span every pagination timeout plus 120 bounded
            # book requests. Renew immediately before that I/O, enforce a wall-time deadline below
            # the writer lease, then renew again before mutable state is reconciled or published.
            # Timeout is a control-plane failure: keep the last immutable snapshot, cancel unsafe
            # liquidity during reconcile, and use the normal bounded retry cadence.
            await self._renew_writer_or_raise(now=now)
            try:
                async with asyncio.timeout(self._settings.market_scan_timeout_seconds):
                    snapshot = await self._scanner.scan(
                        now=now,
                        policy=None if signed_policy is None else signed_policy.policy,
                        pinned_condition_ids=pinned_condition_ids,
                    )
            except TimeoutError as exc:
                await self._renew_writer_or_raise(now=now)
                raise RuntimeError("PUBLIC_SCAN_TIMEOUT") from exc
            except Exception as exc:
                await self._renew_writer_or_raise(now=now)
                raise RuntimeError(
                    f"PUBLIC_SCAN_FAILED:{type(exc).__name__}:{str(exc)[:350]}"
                ) from exc
            await self._renew_writer_or_raise(now=now)
            if not snapshot.candidates:
                raise RuntimeError("PUBLIC_SCAN_EMPTY_PRESERVE_PREVIOUS")
            publish = getattr(self._repository, "publish_market_snapshot", None)
            if publish is None:
                raise RuntimeError("repository cannot persist market snapshots")
            assert self._fence_token is not None
            await publish(snapshot=snapshot, writer_fence=self._fence_token)
        except Exception as exc:
            if str(exc) != "RUNTIME_WRITER_FENCE_LOST":
                self._scan_failure_count += 1
            raise
        self._last_scan_success = now
        self._scan_failure_count = 0

    def _scan_retry_delay_seconds(self) -> int:
        delay = self._settings.market_scan_retry_base_seconds
        # Avoid an unbounded exponent while retaining the exact capped exponential sequence.
        for _ in range(max(0, min(self._scan_failure_count - 1, 31))):
            delay = min(delay * 2, self._settings.market_scan_retry_max_seconds)
            if delay == self._settings.market_scan_retry_max_seconds:
                break
        return delay

    async def _queue_job_if_due(self, now: datetime) -> None:
        if not self._settings.agent_enabled:
            return
        if self._last_job and now - self._last_job < timedelta(
            minutes=self._settings.agent_interval_minutes
        ):
            return
        snapshot = await self._repository.get_latest_snapshot()
        if snapshot is None:
            return
        policy = await self._repository.active_policy(now=now)
        if policy is None:
            return
        ranked_eligible = tuple(
            candidate
            for candidate in snapshot.candidates
            if not RotationValidator.candidate_reasons(candidate, policy.policy, now)
        )
        strategies = await self._repository.list_strategy_states()
        current_condition_ids = tuple(
            strategy.condition_id
            for strategy in strategies
            if strategy.lifecycle is not Lifecycle.STOPPED
        )
        if len(current_condition_ids) > policy.policy.max_active_markets:
            raise RuntimeError("CURRENT_STRATEGY_COUNT_EXCEEDED")

        # A latest Top-20 scan may no longer contain a currently managed market. PostgreSQL
        # deliberately preserves those rows for referential integrity, so include a current
        # market in the Agent choice set only while its market and economics evidence remain
        # individually fresh and it still passes the signed Policy. This lets the Agent retain
        # valid markets during a gradual rotation without laundering stale evidence into a new
        # snapshot.
        markets_by_condition = {
            candidate.condition_id: candidate
            for candidate in await self._repository.list_markets(limit=100)
        }
        current_eligible = tuple(
            candidate
            for condition_id in current_condition_ids
            if (candidate := markets_by_condition.get(condition_id)) is not None
            and self._candidate_evidence_fresh(candidate=candidate, now=now)
            and not RotationValidator.candidate_reasons(candidate, policy.policy, now)
        )
        merged = (*current_eligible, *ranked_eligible)
        seen: set[str] = set()
        eligible = tuple(
            candidate
            for candidate in merged
            if not (candidate.condition_id in seen or seen.add(candidate.condition_id))
        )[:20]
        if not eligible:
            LOGGER.warning("no policy-eligible candidates available for Agent job")
            return
        snapshot = snapshot.model_copy(
            update={
                "candidates": eligible,
                "current_condition_ids": current_condition_ids,
            }
        )
        create = getattr(self._repository, "create_agent_job", None)
        if create is None:
            raise RuntimeError("repository cannot create Agent jobs")
        try:
            _, created = await create(
                snapshot=snapshot,
                requested_by="runtime-scheduler",
                idempotency_key=f"scheduled:{snapshot.sha256()}",
                now=now,
                max_jobs_since=now - timedelta(hours=24),
                max_jobs=self._settings.agent_max_jobs_24h,
            )
        except RuntimeError as exc:
            if str(exc) != "AGENT_JOB_BUDGET_EXHAUSTED":
                raise
            # The rolling job ceiling is an expected scheduler outcome, not a Runtime fault.
            # Preserve the current portfolio and throttle the next attempt to the configured
            # interval instead of poisoning runtime health on every two-second tick.
            self._last_job = now
            LOGGER.info("Agent job budget exhausted; preserving current portfolio")
            return
        if created:
            self._last_job = now

    def _candidate_evidence_fresh(self, *, candidate: MarketCandidate, now: datetime) -> bool:
        maximum_age = timedelta(seconds=self._settings.candidate_max_age_seconds)
        timestamps = (candidate.market_data_at, candidate.economics_at)
        return all(timedelta(0) <= now - timestamp <= maximum_age for timestamp in timestamps)


async def serve_runtime(
    *,
    repository: RuntimeRepository,
    scanner: MarketScanner,
    settings: Settings,
    public_key: Ed25519PublicKey,
) -> None:
    service = RuntimeService(
        repository=repository,
        scanner=scanner,
        settings=settings,
        public_key=public_key,
    )
    if settings.rotation_policy_file is None:
        raise RuntimeError("rotation policy file is required")
    await service.install_policy_file(settings.rotation_policy_file)
    await service.acquire(now=datetime.now(UTC))
    while True:
        started = datetime.now(UTC)
        await service.tick(now=started)
        elapsed = (datetime.now(UTC) - started).total_seconds()
        await asyncio.sleep(max(0.25, settings.runtime_poll_seconds - elapsed))
