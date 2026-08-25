from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from agent_poly.adapters.poly_provider import (
    PolyProviderProposalClient,
    PolyProviderProposalRejected,
    PolyProviderProposalResponse,
    PolyProviderProposalStatusUnknown,
    ProviderConditionTarget,
    ProviderDecision,
    parse_provider_proposal_response,
    proposal_envelope,
    provider_proposal_request_sha256,
)
from agent_poly.application.records import IdempotentResponse
from agent_poly.config import Settings
from agent_poly.domain.types import require_utc
from agent_poly.persistence.protocols import ProviderPublicationRepository

PROVIDER_PUBLICATION_SCOPE = "agent-poly-provider-proposal-v1"
PROVIDER_PUBLICATION_CLAIM_SCOPE = f"{PROVIDER_PUBLICATION_SCOPE}-claim"
PUBLICATION_REPLAY_RETENTION = timedelta(days=365)


class PolyProviderProposalPublisher:
    """Explicit one-shot bridge; it is never called by the background runtime loop."""

    def __init__(
        self,
        *,
        repository: ProviderPublicationRepository,
        settings: Settings,
        client: PolyProviderProposalClient | None = None,
    ) -> None:
        self._repository = repository
        self._settings = settings
        self._client = client or PolyProviderProposalClient(settings)
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def publish(
        self,
        *,
        proposal_id: UUID,
        decision: ProviderDecision,
        conditions: tuple[ProviderConditionTarget, ...],
        now: datetime | None = None,
    ) -> PolyProviderProposalResponse:
        """Publish one already-accepted proposal and safely replay the same request.

        A transport-unknown result is deliberately not cached as terminal locally. The exact
        outbound request is durably pinned before delivery, so a later explicit caller may replay
        only that request with the stable Provider Idempotency-Key.
        """

        current = require_utc(now or datetime.now(UTC), field="now")
        proposal = await self._repository.get_agent_proposal(proposal_id=proposal_id)
        if proposal is None:
            raise PolyProviderProposalRejected("PROPOSAL_NOT_FOUND")
        policy_sha256 = proposal.validation_policy_sha256
        if not policy_sha256:
            raise PolyProviderProposalRejected("PROPOSAL_POLICY_BINDING_MISSING")
        if policy_sha256 != self._settings.poly_provider_proposal_policy_sha256:
            raise PolyProviderProposalRejected("POLY_PROVIDER_POLICY_PIN_MISMATCH")
        try:
            envelope = proposal_envelope(
                proposal,
                policy_sha256=policy_sha256,
                decision=decision,
                conditions=conditions,
            )
        except PolyProviderProposalRejected:
            raise
        except ValueError as exc:
            raise PolyProviderProposalRejected("PROPOSAL_ENVELOPE_INVALID") from exc

        key = f"agent-poly:{proposal_id}"
        request_sha256 = provider_proposal_request_sha256(envelope)
        replay_expires_at = max(
            envelope.expires_at + timedelta(days=30),
            current + PUBLICATION_REPLAY_RETENTION,
        )
        try:
            cached = await self._repository.get_idempotent_response(
                scope=PROVIDER_PUBLICATION_SCOPE,
                key=key,
                request_sha256=request_sha256,
                now=current,
            )
        except RuntimeError as exc:
            raise PolyProviderProposalRejected(
                "IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST"
            ) from exc
        pinned = await self._repository.pin_idempotent_request(
            scope=PROVIDER_PUBLICATION_CLAIM_SCOPE,
            key=key,
            request_sha256=request_sha256,
            expires_at=replay_expires_at,
        )
        if not pinned:
            raise PolyProviderProposalRejected("IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST")
        if cached is not None:
            return parse_provider_proposal_response(
                cached.body,
                envelope=envelope,
                idempotency_key=key,
                request_sha256=request_sha256,
            )

        try:
            result = await self._client.submit_envelope(
                proposal_id=proposal_id,
                envelope=envelope,
            )
        except PolyProviderProposalStatusUnknown:
            # Do not write a terminal local result. The caller may explicitly replay the same
            # stable key, preserving Provider-side durable idempotency and avoiding a new key.
            raise

        await self._repository.put_idempotent_response(
            scope=PROVIDER_PUBLICATION_SCOPE,
            key=key,
            request_sha256=request_sha256,
            response=IdempotentResponse(status_code=200, body=result.model_dump(mode="json")),
            expires_at=replay_expires_at,
        )
        try:
            durable = await self._repository.get_idempotent_response(
                scope=PROVIDER_PUBLICATION_SCOPE,
                key=key,
                request_sha256=request_sha256,
                now=current,
            )
        except RuntimeError as exc:
            raise PolyProviderProposalStatusUnknown(
                "POLY_PROVIDER_LOCAL_RESULT_NOT_DURABLE"
            ) from exc
        if durable is None:
            raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_LOCAL_RESULT_NOT_DURABLE")
        return parse_provider_proposal_response(
            durable.body,
            envelope=envelope,
            idempotency_key=key,
            request_sha256=request_sha256,
        )
