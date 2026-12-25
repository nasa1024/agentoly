from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any

import httpx
from pydantic import Field, StringConstraints, field_validator, model_validator

from agent_poly.application.records import AgentProposalRecord
from agent_poly.config import Settings
from agent_poly.domain.models import DecimalModel, StrictModel
from agent_poly.domain.types import canonical_json, require_utc

WIRE_VERSION = "agent-proposal-v1"
PROPOSAL_PATH = "/api/v1/agent/proposals"
MAX_RESPONSE_BYTES = 1024 * 1024
SHA256_PATTERN = r"^[0-9a-f]{64}$"
REQUIRED_NET_EDGE_SOURCE_KEYS = {
    "reward_share",
    "earnings",
    "rebates",
    "economics",
    "order_scoring",
}
REQUIRED_NET_EDGE_RECEIPT_KEYS = {
    "position_sync_audit_id",
    "calibration_snapshot_id",
    "economics_snapshot_id",
}


def _require_exact_sha256(value: object) -> object:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("hash must be exactly 64 lowercase hexadecimal characters")
    return value


class ProviderDecision(StrEnum):
    NORMAL = "NORMAL"
    CAUTIOUS = "CAUTIOUS"
    HOLD = "HOLD"


class ProviderProposalStatus(StrEnum):
    APPLIED = "APPLIED"
    PARTIAL = "PARTIAL"
    GATED = "GATED"
    HOLD = "HOLD"


class ProviderTargetState(StrEnum):
    RUNNING = "RUNNING"
    GATED = "GATED"


ProviderStrategyId = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
]
ProviderLifecycle = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=80),
]


class ProviderConditionTarget(DecimalModel):
    condition_id: str = Field(min_length=1, max_length=200)
    weight: Decimal = Field(gt=0, le=1)


class ProviderAdmissionEvidence(StrictModel):
    scan_candidate_id: str = Field(min_length=1)
    scan_candidate_sha256: str = Field(pattern=SHA256_PATTERN)
    scanned_at: datetime
    net_edge_evidence_observed_at: datetime
    net_edge_evidence_sha256: str = Field(pattern=SHA256_PATTERN)
    provenance: dict[str, Any]

    @field_validator(
        "scan_candidate_sha256",
        "net_edge_evidence_sha256",
        mode="before",
    )
    @classmethod
    def exact_evidence_hashes(cls, value: object) -> object:
        return _require_exact_sha256(value)

    @field_validator("scanned_at", "net_edge_evidence_observed_at")
    @classmethod
    def utc_evidence_timestamps(cls, value: datetime, info: object) -> datetime:
        return require_utc(value, field=getattr(info, "field_name", "timestamp"))

    @field_validator("provenance")
    @classmethod
    def evidence_provenance(cls, value: dict[str, Any]) -> dict[str, Any]:
        official_sources = value.get("official_sources")
        if (
            set(value) != {"official_sources", *REQUIRED_NET_EDGE_RECEIPT_KEYS}
            or not isinstance(official_sources, dict)
            or not REQUIRED_NET_EDGE_SOURCE_KEYS.issubset(official_sources)
            or any(
                not isinstance(official_sources[key], str)
                or not official_sources[key]
                or official_sources[key] != official_sources[key].strip()
                for key in REQUIRED_NET_EDGE_SOURCE_KEYS
            )
            or any(
                not isinstance(value[key], str)
                or not value[key]
                or value[key] != value[key].strip()
                for key in REQUIRED_NET_EDGE_RECEIPT_KEYS
            )
        ):
            raise ValueError("provider evidence must name non-empty official sources")
        return value


class PolyProviderProposalEnvelope(DecimalModel):
    """The complete outbound capability surface; no execution field can be serialized."""

    decision: ProviderDecision
    conditions: tuple[ProviderConditionTarget, ...] = Field(max_length=3)
    issued_at: datetime
    expires_at: datetime
    ttl_seconds: int = Field(ge=30, le=600)
    snapshot_sha256: str = Field(pattern=SHA256_PATTERN)
    policy_sha256: str = Field(pattern=SHA256_PATTERN)

    @field_validator("snapshot_sha256", "policy_sha256", mode="before")
    @classmethod
    def exact_request_hashes(cls, value: object) -> object:
        return _require_exact_sha256(value)

    @field_validator("issued_at", "expires_at")
    @classmethod
    def utc_timestamps(cls, value: datetime, info: object) -> datetime:
        return require_utc(value, field=getattr(info, "field_name", "timestamp"))

    @model_validator(mode="after")
    def coherent_envelope(self) -> PolyProviderProposalEnvelope:
        condition_ids = [target.condition_id for target in self.conditions]
        if len(condition_ids) != len(set(condition_ids)):
            raise ValueError("provider condition IDs must be unique")
        if self.expires_at - self.issued_at != timedelta(seconds=self.ttl_seconds):
            raise ValueError("provider proposal TTL does not match its timestamps")
        if self.decision is ProviderDecision.HOLD:
            if self.conditions:
                raise ValueError("provider HOLD must not include conditions")
            return self
        if not self.conditions:
            raise ValueError("provider allocation requires conditions")
        if sum((target.weight for target in self.conditions), Decimal("0")) != Decimal("1"):
            raise ValueError("provider condition weights must sum exactly to 1")
        return self


class ProviderTargetResult(DecimalModel):
    condition_id: str = Field(min_length=1, max_length=200)
    strategy_id: ProviderStrategyId | None
    strategy_ids: tuple[ProviderStrategyId, ...] = ()
    state: ProviderTargetState
    lifecycle: ProviderLifecycle | None = None
    lifecycles: tuple[ProviderLifecycle, ...] = ()
    code: str = Field(min_length=1, max_length=200)
    weight: Decimal = Field(gt=0, le=1)
    allocated_notional: Decimal | None = Field(ge=0)
    required_capital: Decimal | None = Field(ge=0)
    evidence: ProviderAdmissionEvidence | None = None

    @model_validator(mode="after")
    def coherent_strategy_evidence(self) -> ProviderTargetResult:
        if len(self.strategy_ids) != len(set(self.strategy_ids)):
            raise ValueError("provider strategy IDs must be unique")
        if self.strategy_id is not None and self.strategy_ids:
            if len(self.strategy_ids) == 1 and self.strategy_ids[0] != self.strategy_id:
                raise ValueError("provider strategy ID must match strategy_ids")
            if len(self.strategy_ids) > 1 and self.strategy_id not in self.strategy_ids:
                raise ValueError("provider strategy ID must be present in strategy_ids")
        if self.strategy_ids and len(self.lifecycles) != len(self.strategy_ids):
            raise ValueError("provider lifecycle evidence must cover every strategy ID")
        if self.state is ProviderTargetState.RUNNING:
            if self.strategy_id is None:
                raise ValueError("running provider target requires a strategy ID")
            if self.strategy_ids and self.strategy_ids != (self.strategy_id,):
                raise ValueError("running provider target must have one matching strategy ID")
            if self.lifecycle != "RUNNING":
                raise ValueError("running provider target requires RUNNING lifecycle")
            if self.lifecycles and self.lifecycles != ("RUNNING",):
                raise ValueError("running provider target lifecycle evidence is inconsistent")
        elif self.lifecycle == "RUNNING" or "RUNNING" in self.lifecycles:
            raise ValueError("gated provider target cannot report RUNNING lifecycle")
        return self


class ProviderRemovedResult(StrictModel):
    condition_id: str = Field(min_length=1, max_length=200)
    strategy_id: str = Field(min_length=1)
    state: str
    code: str = Field(min_length=1, max_length=200)


class PolyProviderProposalResponse(StrictModel):
    wire_version: str
    proposal_id: str
    request_sha256: str = Field(pattern=SHA256_PATTERN)
    decision: ProviderDecision
    status: ProviderProposalStatus
    snapshot_sha256: str = Field(pattern=SHA256_PATTERN)
    policy_sha256: str = Field(pattern=SHA256_PATTERN)
    issued_at: datetime
    expires_at: datetime
    targets: tuple[ProviderTargetResult, ...]
    removed: tuple[ProviderRemovedResult, ...]
    tick: dict[str, Any] | None

    @field_validator(
        "request_sha256",
        "snapshot_sha256",
        "policy_sha256",
        mode="before",
    )
    @classmethod
    def exact_response_hashes(cls, value: object) -> object:
        return _require_exact_sha256(value)

    @field_validator("issued_at", "expires_at")
    @classmethod
    def utc_response_timestamps(cls, value: datetime, info: object) -> datetime:
        return require_utc(value, field=getattr(info, "field_name", "timestamp"))


class PolyProviderProposalError(RuntimeError):
    def __init__(self, code: str, *, status_code: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code


class PolyProviderProposalRejected(PolyProviderProposalError):
    """The provider produced a definite denial before an ambiguous external result."""


class PolyProviderProposalStatusUnknown(PolyProviderProposalError):
    """Delivery or provider persistence may have succeeded; callers must not change the key."""


def canonical_provider_proposal(envelope: PolyProviderProposalEnvelope) -> bytes:
    return canonical_json(envelope.model_dump(mode="json"))


def provider_proposal_request_sha256(envelope: PolyProviderProposalEnvelope) -> str:
    return hashlib.sha256(canonical_provider_proposal(envelope)).hexdigest()


def provider_proposal_signature(
    *,
    secret: bytes,
    idempotency_key: str,
    request_sha256: str,
) -> str:
    message = f"{WIRE_VERSION}\n{idempotency_key}\n{request_sha256}".encode()
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def proposal_envelope(
    proposal: AgentProposalRecord,
    *,
    policy_sha256: str,
) -> PolyProviderProposalEnvelope:
    if proposal.validation_status != "ACCEPTED" or proposal.rejection_reasons:
        raise PolyProviderProposalRejected("PROPOSAL_NOT_DETERMINISTICALLY_ACCEPTED")
    if proposal.validation_policy_sha256 != policy_sha256:
        raise PolyProviderProposalRejected("PROPOSAL_POLICY_BINDING_MISMATCH")
    if len(proposal.target_condition_ids) != len(proposal.relative_weights):
        raise PolyProviderProposalRejected("PROPOSAL_TARGET_WEIGHT_BINDING_MISMATCH")
    decision = ProviderDecision(proposal.mode.value)
    conditions = tuple(
        ProviderConditionTarget(condition_id=condition_id, weight=weight)
        for condition_id, weight in zip(
            proposal.target_condition_ids,
            proposal.relative_weights,
            strict=True,
        )
    )
    delta_seconds = (proposal.expires_at - proposal.generated_at).total_seconds()
    if not delta_seconds.is_integer():
        raise PolyProviderProposalRejected("PROPOSAL_TTL_NOT_WHOLE_SECONDS")
    ttl_seconds = int(delta_seconds)
    if decision is ProviderDecision.HOLD:
        if proposal.target_condition_ids or proposal.relative_weights:
            raise PolyProviderProposalRejected("PROPOSAL_HOLD_BINDING_INVALID")
    try:
        return PolyProviderProposalEnvelope(
            decision=decision,
            conditions=conditions,
            issued_at=proposal.generated_at,
            expires_at=proposal.expires_at,
            ttl_seconds=ttl_seconds,
            snapshot_sha256=proposal.snapshot_sha256,
            policy_sha256=policy_sha256,
        )
    except ValueError as exc:
        raise PolyProviderProposalRejected("PROPOSAL_ENVELOPE_INVALID") from exc


def _validate_response_honesty(
    result: PolyProviderProposalResponse,
    envelope: PolyProviderProposalEnvelope,
) -> None:
    requested = {target.condition_id: target for target in envelope.conditions}
    returned = {target.condition_id: target for target in result.targets}
    if len(returned) != len(result.targets) or set(returned) != set(requested):
        raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_TARGET_COVERAGE_MISMATCH")
    for condition_id, target in returned.items():
        if target.weight != requested[condition_id].weight:
            raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_TARGET_WEIGHT_MISMATCH")
        if len(target.strategy_ids) != len(set(target.strategy_ids)):
            raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_TARGET_STRATEGY_DUPLICATE")
        if target.strategy_id is not None and target.strategy_ids:
            if target.strategy_id not in target.strategy_ids:
                raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_TARGET_STRATEGY_MISMATCH")
        if target.state is ProviderTargetState.RUNNING:
            if (
                target.strategy_id is None
                or target.lifecycle != "RUNNING"
                or target.evidence is None
                or target.allocated_notional is None
                or target.required_capital is None
                or target.required_capital <= 0
                or target.allocated_notional < target.required_capital
            ):
                raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_RUNNING_EVIDENCE_INVALID")
        elif target.lifecycle == "RUNNING" or "RUNNING" in target.lifecycles:
            raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_GATED_EVIDENCE_INVALID")

    strategy_owners: dict[str, str] = {}
    for target in result.targets:
        effective_ids = set(target.strategy_ids)
        if target.strategy_id is not None:
            effective_ids.add(target.strategy_id)
        for strategy_id in effective_ids:
            if strategy_id in strategy_owners:
                raise PolyProviderProposalStatusUnknown(
                    "POLY_PROVIDER_STRATEGY_ID_COVERAGE_INVALID"
                )
            strategy_owners[strategy_id] = f"target:{target.condition_id}"

    removed_ids = [item.condition_id for item in result.removed]
    if len(removed_ids) != len(set(removed_ids)) or set(removed_ids) & set(requested):
        raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_REMOVAL_COVERAGE_INVALID")
    safe_removed_states = {"DRAFT", "PAUSED", "CLOSE_ONLY", "STOPPING", "STOPPED", "ERROR"}
    if any(item.state not in safe_removed_states for item in result.removed):
        raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_REMOVAL_STATE_INVALID")
    for item in result.removed:
        if item.strategy_id in strategy_owners:
            raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_STRATEGY_ID_COVERAGE_INVALID")
        strategy_owners[item.strategy_id] = f"removed:{item.condition_id}"

    if envelope.decision is ProviderDecision.HOLD:
        if (
            result.status is not ProviderProposalStatus.HOLD
            or result.targets
            or result.removed
            or result.tick is not None
        ):
            raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_HOLD_STATUS_MISMATCH")
        return

    strategy_evidence = bool(result.removed) or any(
        target.strategy_id is not None or target.strategy_ids for target in result.targets
    )
    if strategy_evidence != (result.tick is not None):
        raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_TICK_EVIDENCE_MISSING")
    tick_ran = False
    if result.tick is not None:
        raw_ran = result.tick.get("ran")
        if not isinstance(raw_ran, bool):
            raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_TICK_EVIDENCE_INVALID")
        raw_tokens = result.tick.get("tokens")
        if not isinstance(raw_tokens, list):
            raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_TICK_EVIDENCE_INVALID")
        token_strategy_ids: set[str] = set()
        for raw_token in raw_tokens:
            if not isinstance(raw_token, dict):
                raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_TICK_EVIDENCE_INVALID")
            token_strategy_id = raw_token.get("strategy_id")
            if (
                not isinstance(token_strategy_id, str)
                or not token_strategy_id
                or token_strategy_id != token_strategy_id.strip()
            ):
                raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_TICK_EVIDENCE_INVALID")
            if token_strategy_id not in strategy_owners:
                raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_TICK_SCOPE_MISMATCH")
            token_strategy_ids.add(token_strategy_id)
        raw_blocked_code = result.tick.get("blocked_code")
        if raw_ran:
            if raw_blocked_code is not None:
                raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_TICK_EVIDENCE_INVALID")
            running_strategy_ids = {
                target.strategy_id
                for target in result.targets
                if target.state is ProviderTargetState.RUNNING and target.strategy_id is not None
            }
            if not running_strategy_ids.issubset(token_strategy_ids):
                raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_TICK_EVIDENCE_INCOMPLETE")
        elif (
            not isinstance(raw_blocked_code, str)
            or not raw_blocked_code
            or len(raw_blocked_code) > 160
            or raw_blocked_code != raw_blocked_code.strip()
        ):
            raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_TICK_EVIDENCE_INVALID")
        tick_ran = raw_ran

    if result.status is ProviderProposalStatus.HOLD:
        raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_ALLOCATION_STATUS_MISMATCH")
    running_count = sum(target.state is ProviderTargetState.RUNNING for target in result.targets)
    if running_count > 0 and not tick_ran:
        raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_RUNNING_WITHOUT_TICK")
    if running_count == len(result.targets) and tick_ran:
        expected_status = ProviderProposalStatus.APPLIED
    elif running_count > 0:
        expected_status = ProviderProposalStatus.PARTIAL
    else:
        expected_status = ProviderProposalStatus.GATED
    if result.status is not expected_status:
        raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_STATUS_EVIDENCE_MISMATCH")


class PolyProviderProposalClient:
    """One-shot, no-retry publisher for the provider's proposal-only HMAC capability."""

    def __init__(self, settings: Settings, *, client: httpx.AsyncClient | None = None) -> None:
        if not settings.poly_provider_proposal_enabled:
            raise PolyProviderProposalRejected("POLY_PROVIDER_PROPOSAL_DISABLED")
        self._settings = settings
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=settings.poly_provider_proposal_timeout_seconds,
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _secret(self) -> bytes:
        value = self._settings.read_secret(
            self._settings.poly_provider_proposal_hmac_secret_file,
            name="poly-provider proposal HMAC",
        )
        secret = value.encode("utf-8")
        if len(secret) < 32:
            raise PolyProviderProposalRejected("POLY_PROVIDER_PROPOSAL_SECRET_TOO_SHORT")
        return secret

    async def submit(
        self,
        proposal: AgentProposalRecord,
    ) -> PolyProviderProposalResponse:
        envelope = proposal_envelope(
            proposal,
            policy_sha256=self._settings.poly_provider_proposal_policy_sha256,
        )
        return await self.submit_envelope(proposal_id=proposal.proposal_id, envelope=envelope)

    async def submit_envelope(
        self,
        *,
        proposal_id: object,
        envelope: PolyProviderProposalEnvelope,
    ) -> PolyProviderProposalResponse:
        if envelope.policy_sha256 != self._settings.poly_provider_proposal_policy_sha256:
            raise PolyProviderProposalRejected("POLY_PROVIDER_POLICY_PIN_MISMATCH")
        idempotency_key = f"agent-poly:{proposal_id}"
        request_sha256 = provider_proposal_request_sha256(envelope)
        signature = provider_proposal_signature(
            secret=self._secret(),
            idempotency_key=idempotency_key,
            request_sha256=request_sha256,
        )
        try:
            response = await self._client.post(
                f"{self._settings.poly_provider_base_url}{PROPOSAL_PATH}",
                headers={
                    "Content-Type": "application/json",
                    "Idempotency-Key": idempotency_key,
                    "X-Agent-Proposal-Signature": signature,
                },
                content=canonical_provider_proposal(envelope),
            )
        except asyncio.CancelledError as exc:
            # Cancellation can arrive after request bytes reached the Provider. Surface the same
            # no-retry status as a transport failure so callers cannot treat shutdown/timeout as
            # a definite non-application and generate a fresh idempotency key.
            raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_DELIVERY_UNKNOWN") from exc
        except httpx.HTTPError as exc:
            raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_DELIVERY_UNKNOWN") from exc
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_RESPONSE_TOO_LARGE")
        try:
            body = json.loads(response.content)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_RESPONSE_INVALID") from exc
        if response.status_code != 200:
            code = body.get("code") if isinstance(body, dict) else None
            normalized_code = str(code or f"HTTP_{response.status_code}")[:200]
            definite_conflicts = {
                "AGENT_IDEMPOTENCY_KEY_REUSED",
                "AGENT_PROPOSAL_EXPIRED",
                "AGENT_PROPOSAL_NOT_YET_VALID",
                "AUTO_QUOTE_DISABLED",
                "SHADOW_READ_ONLY",
                "TRADING_DISABLED",
                "SHADOW_VALIDATION_MUTATION_FORBIDDEN",
            }
            unknown = (
                200 <= response.status_code < 300
                or response.status_code >= 500
                or response.status_code in {408, 425, 429}
                or normalized_code
                in {
                    "AGENT_PROPOSAL_STATUS_UNKNOWN",
                    "AGENT_PROPOSAL_CONCURRENT_CLAIM",
                }
                or (response.status_code == 409 and normalized_code not in definite_conflicts)
            )
            if unknown:
                raise PolyProviderProposalStatusUnknown(
                    normalized_code,
                    status_code=response.status_code,
                )
            raise PolyProviderProposalRejected(
                normalized_code,
                status_code=response.status_code,
            )
        return parse_provider_proposal_response(
            body,
            envelope=envelope,
            idempotency_key=idempotency_key,
            request_sha256=request_sha256,
        )


def parse_provider_proposal_response(
    body: object,
    *,
    envelope: PolyProviderProposalEnvelope,
    idempotency_key: str,
    request_sha256: str,
) -> PolyProviderProposalResponse:
    try:
        result = PolyProviderProposalResponse.model_validate(body)
    except ValueError as exc:
        raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_RESPONSE_INVALID") from exc
    if (
        result.wire_version != WIRE_VERSION
        or result.proposal_id != idempotency_key
        or result.request_sha256 != request_sha256
        or result.decision is not envelope.decision
        or result.snapshot_sha256 != envelope.snapshot_sha256
        or result.policy_sha256 != envelope.policy_sha256
        or result.issued_at != envelope.issued_at
        or result.expires_at != envelope.expires_at
    ):
        raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_RESPONSE_BINDING_MISMATCH")
    _validate_response_honesty(result, envelope)
    return result
