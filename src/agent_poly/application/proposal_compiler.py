from __future__ import annotations

from datetime import datetime
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from agent_poly.application.records import RotationIntentRecord
from agent_poly.config import Settings
from agent_poly.domain.enums import AgentDecision, IntentStatus
from agent_poly.domain.rotation import AgentSelection, RotationValidator
from agent_poly.persistence.protocols import RuntimeRepository


class ProposalCompiler:
    """Turns untrusted model output into a durable intent after fresh deterministic checks."""

    def __init__(
        self,
        *,
        repository: RuntimeRepository,
        settings: Settings,
        public_key: Ed25519PublicKey,
    ) -> None:
        self._repository = repository
        self._settings = settings
        self._public_key = public_key
        self._validator = RotationValidator()

    async def compile_once(self, *, now: datetime) -> bool:
        proposal = await self._repository.pending_proposal(now=now)
        if proposal is None:
            return False
        if proposal.expires_at < now:
            await self._repository.record_proposal_validation(
                proposal_id=proposal.proposal_id,
                status="EXPIRED",
                policy_sha256=None,
                reasons=("PROPOSAL_EXPIRED",),
                intent=None,
            )
            return True
        if proposal.model_contract_sha256 != self._settings.model_contract_hash:
            await self._repository.record_proposal_validation(
                proposal_id=proposal.proposal_id,
                status="REJECTED",
                policy_sha256=None,
                reasons=("PROPOSAL_MODEL_CONTRACT_MISMATCH",),
                intent=None,
            )
            return True
        snapshot = await self._repository.job_snapshot(job_id=proposal.job_id)
        policy = await self._repository.active_policy(now=now)
        if snapshot is None or policy is None:
            reason = "JOB_SNAPSHOT_UNAVAILABLE" if snapshot is None else "SIGNED_POLICY_UNAVAILABLE"
            await self._repository.record_proposal_validation(
                proposal_id=proposal.proposal_id,
                status="REJECTED",
                policy_sha256=None if policy is None else policy.policy.sha256(),
                reasons=(reason,),
                intent=None,
            )
            return True
        strategies = await self._repository.list_strategy_states()
        # The model owns NORMAL/CAUTIOUS/HOLD and ordered relative weights. The runtime's
        # narrower HOLD/REBALANCE action is derived, never independently supplied or persisted by
        # an operator publication command.
        rotation_decision = proposal.decision
        selection = AgentSelection(
            decision=rotation_decision,
            target_condition_ids=proposal.target_condition_ids,
            portfolio_rationale=proposal.portfolio_rationale,
            confidence=proposal.confidence,
        )
        result = self._validator.validate(
            selection=selection,
            snapshot=snapshot,
            snapshot_sha256=snapshot.sha256(),
            expected_snapshot_sha256=proposal.snapshot_sha256,
            strategies=strategies,
            signed_policy=policy,
            signature_valid=policy.verify(self._public_key),
            now=now,
            build_sha=self._settings.build_sha,
            decision_policy_hash=self._settings.decision_policy_hash,
            risk_policy_hash=self._settings.risk_policy_hash,
            model_contract_hash=self._settings.model_contract_hash,
            max_snapshot_age_seconds=self._settings.candidate_max_age_seconds,
        )
        intent = None
        if result.allowed and rotation_decision is AgentDecision.REBALANCE:
            intent = RotationIntentRecord(
                intent_id=uuid4(),
                proposal_id=proposal.proposal_id,
                policy_id=policy.policy.policy_id,
                target_condition_ids=proposal.target_condition_ids,
                additions=result.additions,
                removals=result.removals,
                close_only=result.close_only,
                status=IntentStatus.PENDING,
                created_at=now,
            )
        await self._repository.record_proposal_validation(
            proposal_id=proposal.proposal_id,
            status="ACCEPTED" if result.allowed else "REJECTED",
            policy_sha256=policy.policy.sha256(),
            reasons=result.reasons,
            intent=intent,
        )
        return True
