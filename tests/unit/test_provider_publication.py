from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from agent_poly.adapters.poly_provider import (
    PolyProviderProposalClient,
    PolyProviderProposalRejected,
    PolyProviderProposalStatusUnknown,
    canonical_provider_proposal,
    parse_provider_proposal_response,
    provider_proposal_request_sha256,
)
from agent_poly.application.provider_publication import (
    PROVIDER_PUBLICATION_CLAIM_SCOPE,
    PROVIDER_PUBLICATION_SCOPE,
    PolyProviderProposalPublisher,
)
from agent_poly.application.records import AgentProposalRecord, IdempotentResponse
from agent_poly.config import Environment, ProcessRole, Settings
from agent_poly.domain.enums import AgentMode
from agent_poly.persistence.memory import InMemoryRepository

SECRET = "0123456789abcdef0123456789abcdef"
POLICY_SHA256 = "a" * 64
SNAPSHOT_SHA256 = "b" * 64
PROPOSAL_ID = UUID("123e4567-e89b-12d3-a456-426614174000")
ISSUED_AT = datetime(2026, 8, 25, 1, 2, 3, tzinfo=UTC)


def _proposal(
    *,
    mode: AgentMode = AgentMode.CAUTIOUS,
    weights: tuple[Decimal, ...] | None = None,
) -> AgentProposalRecord:
    targets = () if mode is AgentMode.HOLD else ("cond-a", "cond-b")
    if weights is None:
        weights = () if mode is AgentMode.HOLD else (Decimal("0.4"), Decimal("0.6"))
    return AgentProposalRecord(
        proposal_id=PROPOSAL_ID,
        job_id=UUID("223e4567-e89b-12d3-a456-426614174000"),
        mode=mode,
        target_condition_ids=targets,
        relative_weights=weights,
        portfolio_rationale="bounded",
        confidence=Decimal("0.7"),
        snapshot_sha256=SNAPSHOT_SHA256,
        model_contract_sha256="model",
        provider="fake",
        model_name="fake",
        generated_at=ISSUED_AT,
        expires_at=ISSUED_AT + timedelta(seconds=120),
        validation_status="ACCEPTED",
        validation_policy_sha256=POLICY_SHA256,
    )


def _settings(secret_file: Path, **updates: object) -> Settings:
    values: dict[str, object] = {
        "env": Environment.TEST,
        "process_role": ProcessRole.RUNTIME,
        "poly_provider_proposal_enabled": True,
        "poly_provider_base_url": "http://127.0.0.1:8000",
        "poly_provider_proposal_hmac_secret_file": secret_file,
        "poly_provider_proposal_policy_sha256": POLICY_SHA256,
    }
    values.update(updates)
    return Settings(**values)


def _response(request: httpx.Request, *, hold: bool = False) -> dict:
    payload = json.loads(request.content)
    from agent_poly.adapters.poly_provider import PolyProviderProposalEnvelope

    envelope = PolyProviderProposalEnvelope.model_validate(payload)
    targets = []
    if not hold:
        for index, target in enumerate(payload["conditions"]):
            targets.append(
                {
                    "condition_id": target["condition_id"],
                    "strategy_id": f"strategy-{index}",
                    "state": "RUNNING",
                    "lifecycle": "RUNNING",
                    "code": "RUNNING",
                    "weight": target["weight"],
                    "allocated_notional": "10",
                    "required_capital": "5",
                    "evidence": {
                        "scan_candidate_id": f"candidate-{index}",
                        "scan_candidate_sha256": "c" * 64,
                        "scanned_at": payload["issued_at"],
                        "net_edge_evidence_observed_at": payload["issued_at"],
                        "net_edge_evidence_sha256": "d" * 64,
                        "provenance": {
                            "official_sources": {
                                "reward_share": "reward",
                                "earnings": "earnings",
                                "rebates": "rebates",
                                "economics": "economics",
                                "order_scoring": "order-scoring",
                            },
                            "position_sync_audit_id": "position",
                            "calibration_snapshot_id": "calibration",
                            "economics_snapshot_id": "economics-snapshot",
                        },
                    },
                }
            )
    body = {
        "wire_version": "agent-proposal-v1",
        "proposal_id": request.headers["Idempotency-Key"],
        "request_sha256": provider_proposal_request_sha256(envelope),
        "decision": payload["decision"],
        "status": "HOLD" if hold else "APPLIED",
        "snapshot_sha256": payload["snapshot_sha256"],
        "policy_sha256": payload["policy_sha256"],
        "issued_at": payload["issued_at"],
        "expires_at": payload["expires_at"],
        "targets": targets,
        "removed": [],
        "tick": (
            None
            if hold
            else {
                "ran": True,
                "tokens": [{"strategy_id": f"strategy-{index}"} for index, _ in enumerate(targets)],
            }
        ),
    }
    return body


@pytest.mark.asyncio
async def test_explicit_publication_supports_cautious_weights_and_durable_local_replay(
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET, encoding="utf-8")
    settings = _settings(secret_file)
    repository = InMemoryRepository()
    repository.proposals[PROPOSAL_ID] = _proposal()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        payload = json.loads(request.content)
        assert payload["decision"] == "CAUTIOUS"
        assert [target["condition_id"] for target in payload["conditions"]] == [
            "cond-a",
            "cond-b",
        ]
        assert [target["weight"] for target in payload["conditions"]] == ["0.4", "0.6"]
        return httpx.Response(200, json=_response(request))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = PolyProviderProposalClient(settings, client=transport)
        publisher = PolyProviderProposalPublisher(
            repository=repository,
            settings=settings,
            client=client,
        )
        first = await publisher.publish(
            proposal_id=PROPOSAL_ID,
            now=ISSUED_AT,
        )
        second = await publisher.publish(
            proposal_id=PROPOSAL_ID,
            now=ISSUED_AT,
        )

    assert first.status.value == "APPLIED"
    assert second.request_sha256 == first.request_sha256
    assert calls == 1
    cached = await repository.get_idempotent_response(
        scope="agent-poly-provider-proposal-v1",
        key=f"agent-poly:{PROPOSAL_ID}",
        request_sha256=first.request_sha256,
        now=ISSUED_AT,
    )
    assert isinstance(cached, IdempotentResponse)


@pytest.mark.asyncio
async def test_unknown_delivery_can_be_explicitly_replayed_with_same_key(tmp_path: Path) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET, encoding="utf-8")
    settings = _settings(secret_file)
    repository = InMemoryRepository()
    repository.proposals[PROPOSAL_ID] = _proposal()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("deadline", request=request)
        return httpx.Response(200, json=_response(request))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = PolyProviderProposalClient(settings, client=transport)
        publisher = PolyProviderProposalPublisher(
            repository=repository,
            settings=settings,
            client=client,
        )
        with pytest.raises(PolyProviderProposalStatusUnknown, match="DELIVERY_UNKNOWN"):
            await publisher.publish(
                proposal_id=PROPOSAL_ID,
                now=ISSUED_AT,
            )
        result = await publisher.publish(
            proposal_id=PROPOSAL_ID,
            now=ISSUED_AT,
        )

    assert result.status.value == "APPLIED"
    assert calls == 2


@pytest.mark.asyncio
async def test_unknown_delivery_pins_request_and_rejects_changed_plan(tmp_path: Path) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET, encoding="utf-8")
    settings = _settings(secret_file)
    repository = InMemoryRepository()
    repository.proposals[PROPOSAL_ID] = _proposal()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("deadline", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = PolyProviderProposalClient(settings, client=transport)
        publisher = PolyProviderProposalPublisher(
            repository=repository,
            settings=settings,
            client=client,
        )
        with pytest.raises(PolyProviderProposalStatusUnknown, match="DELIVERY_UNKNOWN"):
            await publisher.publish(
                proposal_id=PROPOSAL_ID,
                now=ISSUED_AT,
            )
        key = f"agent-poly:{PROPOSAL_ID}"
        claim = repository.idempotency[(PROVIDER_PUBLICATION_CLAIM_SCOPE, key)]
        assert claim[1] == IdempotentResponse(status_code=102, body={"state": "CLAIMED"})
        assert (PROVIDER_PUBLICATION_SCOPE, key) not in repository.idempotency
        repository.proposals[PROPOSAL_ID] = _proposal(
            mode=AgentMode.NORMAL,
            weights=(Decimal("0.5"), Decimal("0.5")),
        )
        with pytest.raises(
            PolyProviderProposalRejected,
            match="IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST",
        ):
            await publisher.publish(
                proposal_id=PROPOSAL_ID,
                now=ISSUED_AT,
            )

    assert calls == 1


class _BlockingUnknownClient:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def submit_envelope(self, **_kwargs: object) -> None:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        raise PolyProviderProposalStatusUnknown("POLY_PROVIDER_DELIVERY_UNKNOWN")


@pytest.mark.asyncio
async def test_concurrent_changed_plan_fails_against_durable_request_pin(tmp_path: Path) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET, encoding="utf-8")
    settings = _settings(secret_file)
    repository = InMemoryRepository()
    repository.proposals[PROPOSAL_ID] = _proposal()
    client = _BlockingUnknownClient()
    publisher = PolyProviderProposalPublisher(
        repository=repository,
        settings=settings,
        client=client,
    )

    first = asyncio.create_task(
        publisher.publish(
            proposal_id=PROPOSAL_ID,
            now=ISSUED_AT,
        )
    )
    await client.started.wait()
    repository.proposals[PROPOSAL_ID] = _proposal(
        mode=AgentMode.NORMAL,
        weights=(Decimal("0.5"), Decimal("0.5")),
    )
    with pytest.raises(
        PolyProviderProposalRejected,
        match="IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST",
    ):
        await publisher.publish(
            proposal_id=PROPOSAL_ID,
            now=ISSUED_AT,
        )
    client.release.set()
    with pytest.raises(PolyProviderProposalStatusUnknown, match="DELIVERY_UNKNOWN"):
        await first

    assert client.calls == 1


class _ConcurrentSuccessClient:
    def __init__(
        self,
        *,
        started: asyncio.Event,
        release: asyncio.Event,
        strategy_prefix: str,
    ) -> None:
        self.started = started
        self.release = release
        self.strategy_prefix = strategy_prefix
        self.calls = 0

    async def submit_envelope(self, *, proposal_id: object, envelope: object):
        from agent_poly.adapters.poly_provider import PolyProviderProposalEnvelope

        parsed_envelope = PolyProviderProposalEnvelope.model_validate(envelope)
        self.calls += 1
        self.started.set()
        await self.release.wait()
        key = f"agent-poly:{proposal_id}"
        request = httpx.Request(
            "POST",
            "http://127.0.0.1:8000/api/v1/agent/proposals",
            headers={"Idempotency-Key": key},
            content=canonical_provider_proposal(parsed_envelope),
        )
        body = _response(request)
        for index, target in enumerate(body["targets"]):
            target["strategy_id"] = f"{self.strategy_prefix}-{index}"
            body["tick"]["tokens"][index]["strategy_id"] = f"{self.strategy_prefix}-{index}"
        request_sha256 = provider_proposal_request_sha256(parsed_envelope)
        return parse_provider_proposal_response(
            body,
            envelope=parsed_envelope,
            idempotency_key=key,
            request_sha256=request_sha256,
        )


@pytest.mark.asyncio
async def test_concurrent_same_request_returns_one_durable_first_writer_result(
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET, encoding="utf-8")
    settings = _settings(secret_file)
    repository = InMemoryRepository()
    repository.proposals[PROPOSAL_ID] = _proposal()
    first_started = asyncio.Event()
    second_started = asyncio.Event()
    release = asyncio.Event()
    first_client = _ConcurrentSuccessClient(
        started=first_started,
        release=release,
        strategy_prefix="first",
    )
    second_client = _ConcurrentSuccessClient(
        started=second_started,
        release=release,
        strategy_prefix="second",
    )
    first_publisher = PolyProviderProposalPublisher(
        repository=repository,
        settings=settings,
        client=first_client,
    )
    second_publisher = PolyProviderProposalPublisher(
        repository=repository,
        settings=settings,
        client=second_client,
    )

    first = asyncio.create_task(
        first_publisher.publish(
            proposal_id=PROPOSAL_ID,
            now=ISSUED_AT,
        )
    )
    second = asyncio.create_task(
        second_publisher.publish(
            proposal_id=PROPOSAL_ID,
            now=ISSUED_AT,
        )
    )
    await asyncio.gather(first_started.wait(), second_started.wait())
    release.set()
    first_result, second_result = await asyncio.gather(first, second)

    assert first_result == second_result
    assert first_result.targets[0].strategy_id in {"first-0", "second-0"}
    assert first_client.calls == second_client.calls == 1
    request_sha256 = first_result.request_sha256
    durable = await repository.get_idempotent_response(
        scope=PROVIDER_PUBLICATION_SCOPE,
        key=f"agent-poly:{PROPOSAL_ID}",
        request_sha256=request_sha256,
        now=ISSUED_AT,
    )
    assert durable is not None
    assert durable.body == first_result.model_dump(mode="json")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("persistence_mode", "expected_code"),
    [
        ("missing", "LOCAL_RESULT_NOT_DURABLE"),
        ("malformed", "RESPONSE_INVALID"),
    ],
)
async def test_success_requires_a_valid_durable_result_before_returning(
    persistence_mode: str,
    expected_code: str,
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET, encoding="utf-8")
    settings = _settings(secret_file)
    repository = InMemoryRepository()
    repository.proposals[PROPOSAL_ID] = _proposal()

    async def persist_result(**kwargs: object) -> None:
        if persistence_mode == "missing":
            return
        expires_at = kwargs["expires_at"]
        assert isinstance(expires_at, datetime)
        repository.idempotency[(str(kwargs["scope"]), str(kwargs["key"]))] = (
            str(kwargs["request_sha256"]),
            IdempotentResponse(status_code=200, body={"malformed": True}),
            expires_at,
        )

    repository.put_idempotent_response = persist_result

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_response(request))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        client = PolyProviderProposalClient(settings, client=transport)
        publisher = PolyProviderProposalPublisher(
            repository=repository,
            settings=settings,
            client=client,
        )
        with pytest.raises(PolyProviderProposalStatusUnknown, match=expected_code):
            await publisher.publish(
                proposal_id=PROPOSAL_ID,
                now=ISSUED_AT,
            )


@pytest.mark.asyncio
async def test_policy_pin_mismatch_is_rejected_before_network(tmp_path: Path) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET, encoding="utf-8")
    settings = _settings(secret_file, poly_provider_proposal_policy_sha256="e" * 64)
    repository = InMemoryRepository()
    repository.proposals[PROPOSAL_ID] = _proposal()

    def must_not_call(_request: httpx.Request) -> httpx.Response:
        pytest.fail("network")

    async with httpx.AsyncClient(transport=httpx.MockTransport(must_not_call)) as transport:
        client = PolyProviderProposalClient(settings, client=transport)
        publisher = PolyProviderProposalPublisher(
            repository=repository,
            settings=settings,
            client=client,
        )
        with pytest.raises(PolyProviderProposalRejected, match="POLY_PROVIDER_POLICY_PIN_MISMATCH"):
            await publisher.publish(
                proposal_id=PROPOSAL_ID,
                now=ISSUED_AT,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "reasons"),
    [("PENDING", ()), ("REJECTED", ("POLICY_REJECTED",)), ("ACCEPTED", ("INCOHERENT",))],
)
async def test_only_clean_accepted_proposal_can_reach_network(
    status: str,
    reasons: tuple[str, ...],
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET, encoding="utf-8")
    settings = _settings(secret_file)
    repository = InMemoryRepository()
    repository.proposals[PROPOSAL_ID] = _proposal().model_copy(
        update={"validation_status": status, "rejection_reasons": reasons}
    )

    def must_not_call(_request: httpx.Request) -> httpx.Response:
        pytest.fail("network")

    async with httpx.AsyncClient(transport=httpx.MockTransport(must_not_call)) as transport:
        publisher = PolyProviderProposalPublisher(
            repository=repository,
            settings=settings,
            client=PolyProviderProposalClient(settings, client=transport),
        )
        with pytest.raises(
            PolyProviderProposalRejected,
            match="PROPOSAL_NOT_DETERMINISTICALLY_ACCEPTED",
        ):
            await publisher.publish(proposal_id=PROPOSAL_ID, now=ISSUED_AT)
