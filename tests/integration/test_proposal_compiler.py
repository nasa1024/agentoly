from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from agent_poly.application.proposal_compiler import ProposalCompiler
from agent_poly.application.records import AgentProposalRecord
from agent_poly.config import Environment, Settings
from agent_poly.domain.enums import AgentMode, Lifecycle
from agent_poly.domain.models import StrategyState
from agent_poly.persistence.memory import InMemoryRepository
from tests.conftest import make_candidate, make_signed_policy, make_snapshot


def compiler_settings() -> Settings:
    return Settings(
        env=Environment.TEST,
        build_sha="build",
        decision_policy_hash="decision",
        risk_policy_hash="risk",
        model_contract_hash="model",
    )


async def seed_proposal(
    repository: InMemoryRepository,
    fixed_now: datetime,
    *,
    target: str = "new",
) -> AgentProposalRecord:
    candidate = make_candidate(fixed_now, condition_id=target, expected_daily="5")
    snapshot = make_snapshot(fixed_now, candidate)
    job, _ = await repository.create_agent_job(
        snapshot=snapshot,
        requested_by="test",
        idempotency_key=f"compiler-{uuid4()}",
        now=fixed_now,
        max_jobs_since=fixed_now - timedelta(hours=1),
        max_jobs=12,
    )
    claimed = await repository.claim_agent_job(worker_id="worker", now=fixed_now, lease_seconds=120)
    assert claimed is not None and claimed.lease_token is not None
    proposal = AgentProposalRecord(
        proposal_id=uuid4(),
        job_id=job.job_id,
        mode=AgentMode.NORMAL,
        target_condition_ids=(target,),
        relative_weights=(Decimal("1"),),
        portfolio_rationale="bounded rotation",
        confidence=Decimal("0.7"),
        snapshot_sha256=snapshot.sha256(),
        model_contract_sha256="model",
        provider="fake",
        model_name="fake",
        generated_at=fixed_now,
        expires_at=fixed_now + timedelta(minutes=10),
    )
    assert await repository.complete_agent_job(
        job_id=job.job_id,
        lease_token=claimed.lease_token,
        proposal=proposal,
        now=fixed_now,
    )
    return proposal


@pytest.mark.asyncio
async def test_signed_policy_compiles_proposal_to_intent(fixed_now: datetime) -> None:
    repository = InMemoryRepository()
    proposal = await seed_proposal(repository, fixed_now)
    signed, private = make_signed_policy(fixed_now)
    await repository.install_policy(signed_policy=signed, signature_valid=True)
    compiler = ProposalCompiler(
        repository=repository,
        settings=compiler_settings(),
        public_key=private.public_key(),
    )
    assert await compiler.compile_once(now=fixed_now)
    compiled = repository.proposals[proposal.proposal_id]
    assert compiled.validation_status == "ACCEPTED"
    assert compiled.validation_policy_sha256 == signed.policy.sha256()
    assert len(repository.pending_intents) == 1
    assert repository.pending_intents[0].additions == ("new",)


@pytest.mark.asyncio
async def test_zero_fills_are_not_a_compiler_admission_requirement(
    fixed_now: datetime,
) -> None:
    """Selection admission depends on current deterministic evidence, not fill activity."""

    repository = InMemoryRepository()
    proposal = await seed_proposal(repository, fixed_now)
    signed, private = make_signed_policy(fixed_now)
    await repository.install_policy(signed_policy=signed, signature_valid=True)

    assert repository.shadow_fills == []
    compiler = ProposalCompiler(
        repository=repository,
        settings=compiler_settings(),
        public_key=private.public_key(),
    )
    assert await compiler.compile_once(now=fixed_now)

    compiled = repository.proposals[proposal.proposal_id]
    assert compiled.validation_status == "ACCEPTED"
    assert repository.shadow_fills == []
    assert len(repository.pending_intents) == 1


@pytest.mark.asyncio
async def test_agent_selection_is_not_authorization_without_valid_signature(
    fixed_now: datetime,
) -> None:
    repository = InMemoryRepository()
    proposal = await seed_proposal(repository, fixed_now)
    signed, _ = make_signed_policy(fixed_now)
    _, unrelated = make_signed_policy(fixed_now)
    repository.signed_policy = signed
    compiler = ProposalCompiler(
        repository=repository,
        settings=compiler_settings(),
        public_key=unrelated.public_key(),
    )
    assert await compiler.compile_once(now=fixed_now)
    rejected = repository.proposals[proposal.proposal_id]
    assert rejected.validation_status == "REJECTED"
    assert "POLICY_SIGNATURE_INVALID" in rejected.rejection_reasons
    assert repository.pending_intents == []


@pytest.mark.asyncio
async def test_rotation_waits_close_only_until_flat_before_replacement(
    fixed_now: datetime,
) -> None:
    repository = InMemoryRepository()
    await seed_proposal(repository, fixed_now)
    repository.strategies["old"] = StrategyState(
        strategy_id="old",
        condition_id="old",
        lifecycle=Lifecycle.RUNNING,
        allocated_capital_pusd=Decimal("50"),
        expected_daily_pusd=Decimal("1"),
        position_quantity=Decimal("5"),
    )
    signed, private = make_signed_policy(fixed_now)
    await repository.install_policy(signed_policy=signed, signature_valid=True)
    compiler = ProposalCompiler(
        repository=repository,
        settings=compiler_settings(),
        public_key=private.public_key(),
    )
    assert await compiler.compile_once(now=fixed_now)
    intent = repository.pending_intents[0]
    assert not await repository.apply_rotation_intent(
        intent_id=intent.intent_id,
        base_capital_pusd=Decimal("50"),
        now=fixed_now,
    )
    assert repository.strategies["old"].lifecycle is Lifecycle.CLOSE_ONLY
    assert not any(item.condition_id == "new" for item in repository.strategies.values())

    repository.strategies["old"] = repository.strategies["old"].model_copy(
        update={"position_quantity": Decimal("0"), "open_buy_quantity": Decimal("0")}
    )
    assert await repository.apply_rotation_intent(
        intent_id=intent.intent_id,
        base_capital_pusd=Decimal("50"),
        now=fixed_now + timedelta(minutes=5),
    )
    assert repository.strategies["old"].lifecycle is Lifecycle.STOPPED
    assert any(
        item.condition_id == "new" and item.lifecycle is Lifecycle.RUNNING
        for item in repository.strategies.values()
    )
