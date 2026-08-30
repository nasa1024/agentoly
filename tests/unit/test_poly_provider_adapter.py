from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import ValidationError

from agent_poly.adapters.poly_provider import (
    PolyProviderProposalClient,
    PolyProviderProposalEnvelope,
    PolyProviderProposalRejected,
    PolyProviderProposalStatusUnknown,
    ProviderConditionTarget,
    ProviderDecision,
    canonical_provider_proposal,
    proposal_envelope,
    provider_proposal_request_sha256,
    provider_proposal_signature,
)
from agent_poly.application.records import AgentProposalRecord
from agent_poly.config import Environment, ProcessRole, Settings
from agent_poly.domain.enums import AgentMode

SECRET_TEXT = "0123456789abcdef0123456789abcdef"
POLICY_SHA256 = "a" * 64
SNAPSHOT_SHA256 = "b" * 64
PROPOSAL_ID = UUID("123e4567-e89b-12d3-a456-426614174000")
ISSUED_AT = datetime(2026, 8, 25, 1, 2, 3, tzinfo=UTC)


def _proposal(
    *,
    mode: AgentMode = AgentMode.CAUTIOUS,
    targets: tuple[str, ...] = ("cond-a", "cond-b"),
    weights: tuple[Decimal, ...] | None = None,
) -> AgentProposalRecord:
    if weights is None:
        if mode is AgentMode.HOLD:
            weights = ()
        elif len(targets) == 1:
            weights = (Decimal("1"),)
        elif len(targets) == 2:
            weights = (Decimal("0.4"), Decimal("0.6"))
        else:
            raise ValueError("tests with three targets must provide exact weights")
    return AgentProposalRecord(
        proposal_id=PROPOSAL_ID,
        job_id=UUID("223e4567-e89b-12d3-a456-426614174000"),
        mode=mode,
        target_condition_ids=targets,
        relative_weights=weights,
        portfolio_rationale="bounded rotation",
        confidence=Decimal("0.75"),
        snapshot_sha256=SNAPSHOT_SHA256,
        model_contract_sha256="model-contract",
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
        "poly_provider_base_url": "http://127.0.0.1:8000/",
        "poly_provider_proposal_hmac_secret_file": secret_file,
        "poly_provider_proposal_policy_sha256": POLICY_SHA256,
    }
    values.update(updates)
    return Settings(**values)


async def _submit(
    client: PolyProviderProposalClient,
    proposal: AgentProposalRecord | None = None,
):
    return await client.submit(proposal or _proposal())


def _success_body(request: httpx.Request, *, status: str = "APPLIED") -> dict:
    payload = json.loads(request.content)
    request_sha256 = provider_proposal_request_sha256(
        PolyProviderProposalEnvelope.model_validate(payload)
    )
    return {
        "wire_version": "agent-proposal-v1",
        "proposal_id": request.headers["Idempotency-Key"],
        "request_sha256": request_sha256,
        "decision": payload["decision"],
        "status": status,
        "snapshot_sha256": payload["snapshot_sha256"],
        "policy_sha256": payload["policy_sha256"],
        "issued_at": payload["issued_at"],
        "expires_at": payload["expires_at"],
        "targets": [
            {
                "condition_id": target["condition_id"],
                "strategy_id": f"strategy-{index}",
                "state": "RUNNING",
                "lifecycle": "RUNNING",
                "code": "STRATEGY_ALREADY_RUNNING",
                "weight": target["weight"],
                "allocated_notional": "10",
                "required_capital": "6.325",
                "evidence": {
                    "scan_candidate_id": f"candidate-{index}",
                    "scan_candidate_sha256": "c" * 64,
                    "scanned_at": payload["issued_at"],
                    "net_edge_evidence_observed_at": payload["issued_at"],
                    "net_edge_evidence_sha256": "d" * 64,
                    "provenance": {
                        "official_sources": {
                            "reward_share": "/rewards/user/percentages",
                            "earnings": "/rewards/user",
                            "rebates": "/rebates/current",
                            "economics": "/clob-markets/{condition_id}",
                            "order_scoring": "/order-scoring",
                        },
                        "position_sync_audit_id": "position-sync-audit",
                        "calibration_snapshot_id": "calibration-snapshot",
                        "economics_snapshot_id": "economics-snapshot",
                    },
                },
            }
            for index, target in enumerate(payload["conditions"])
        ],
        "removed": [],
        "tick": {
            "ran": True,
            "tokens": [
                {"strategy_id": f"strategy-{index}"}
                for index, _target in enumerate(payload["conditions"])
            ],
        },
    }


def test_provider_proposal_configuration_is_default_off_and_fail_closed(tmp_path: Path) -> None:
    assert Settings().poly_provider_proposal_enabled is False
    with pytest.raises(ValidationError, match="only the deterministic runtime"):
        Settings(poly_provider_proposal_enabled=True, process_role=ProcessRole.WORKER)
    with pytest.raises(ValidationError, match="settings missing"):
        Settings(poly_provider_proposal_enabled=True, process_role=ProcessRole.RUNTIME)
    with pytest.raises(ValidationError, match="lowercase SHA-256"):
        Settings(poly_provider_proposal_policy_sha256="A" * 64)
    for invalid_url in (
        "http://remote.example:8000",
        "https://user:pass@provider.example",
        "https://provider.example/path?query=1",
        "https://provider.example/path#fragment",
    ):
        with pytest.raises(ValidationError):
            Settings(poly_provider_base_url=invalid_url)
    assert (
        Settings(poly_provider_base_url="https://provider.example:8443").poly_provider_base_url
        == "https://provider.example:8443"
    )

    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")
    with pytest.raises(PolyProviderProposalRejected, match="DISABLED"):
        PolyProviderProposalClient(Settings(poly_provider_proposal_hmac_secret_file=secret_file))


def test_envelope_uses_only_persisted_mode_weights_and_hold_has_no_targets() -> None:
    three = proposal_envelope(
        _proposal(
            mode=AgentMode.CAUTIOUS,
            targets=("cond-a", "cond-b", "cond-c"),
            weights=(Decimal("0.2"), Decimal("0.3"), Decimal("0.5")),
        ),
        policy_sha256=POLICY_SHA256,
    )
    assert three.decision is ProviderDecision.CAUTIOUS
    assert tuple(target.condition_id for target in three.conditions) == (
        "cond-a",
        "cond-b",
        "cond-c",
    )
    assert sum((target.weight for target in three.conditions), Decimal("0")) == Decimal("1")

    hold = proposal_envelope(
        _proposal(mode=AgentMode.HOLD, targets=()),
        policy_sha256=POLICY_SHA256,
    )
    assert hold.decision is ProviderDecision.HOLD
    assert hold.conditions == ()
    assert set(hold.model_dump(mode="json")) == {
        "decision",
        "conditions",
        "issued_at",
        "expires_at",
        "ttl_seconds",
        "snapshot_sha256",
        "policy_sha256",
    }

    pending = _proposal().model_copy(update={"validation_status": "PENDING"})
    with pytest.raises(PolyProviderProposalRejected, match="NOT_DETERMINISTICALLY_ACCEPTED"):
        proposal_envelope(
            pending,
            policy_sha256=POLICY_SHA256,
        )


def test_provider_wire_contract_matches_poly_provider_known_vector() -> None:
    envelope = PolyProviderProposalEnvelope(
        decision=ProviderDecision.NORMAL,
        conditions=(
            ProviderConditionTarget(condition_id="cond-a", weight=Decimal("0.5")),
            ProviderConditionTarget(condition_id="cond-b", weight=Decimal("0.5")),
        ),
        issued_at=ISSUED_AT,
        expires_at=ISSUED_AT + timedelta(seconds=120),
        ttl_seconds=120,
        snapshot_sha256=SNAPSHOT_SHA256,
        policy_sha256=POLICY_SHA256,
    )
    expected_canonical = (
        '{"conditions":[{"condition_id":"cond-a","weight":"0.5"},'
        '{"condition_id":"cond-b","weight":"0.5"}],"decision":"NORMAL",'
        '"expires_at":"2026-08-25T01:04:03Z","issued_at":"2026-08-25T01:02:03Z",'
        f'"policy_sha256":"{POLICY_SHA256}","snapshot_sha256":"{SNAPSHOT_SHA256}",'
        '"ttl_seconds":120}'
    )
    assert canonical_provider_proposal(envelope).decode() == expected_canonical
    request_sha256 = provider_proposal_request_sha256(envelope)
    assert request_sha256 == "01c6c17d1cd28a565d5b0de4293bc881d15ac11dd28a993d25ab9db544d47c47"
    assert (
        provider_proposal_signature(
            secret=SECRET_TEXT.encode(),
            idempotency_key=f"agent-poly:{PROPOSAL_ID}",
            request_sha256=request_sha256,
        )
        == "17bb8d48a41a0cd875e4739f0b4f6bcc892c3bfbaa777fe06f5b9f9241eeea86"
    )


def test_provider_hash_fields_reject_prefix_or_suffix_bytes() -> None:
    base = {
        "decision": "HOLD",
        "conditions": [],
        "issued_at": ISSUED_AT,
        "expires_at": ISSUED_AT + timedelta(seconds=120),
        "ttl_seconds": 120,
        "snapshot_sha256": SNAPSHOT_SHA256,
        "policy_sha256": POLICY_SHA256,
    }
    for field in ("snapshot_sha256", "policy_sha256"):
        for invalid in (
            f"x{POLICY_SHA256}y",
            f" {POLICY_SHA256}",
            f"{POLICY_SHA256} ",
            f"{POLICY_SHA256}\n",
            f"{POLICY_SHA256}\r\n",
        ):
            with pytest.raises(ValidationError):
                PolyProviderProposalEnvelope.model_validate({**base, field: invalid})

    secret_file = Path("unused-secret-file")
    for invalid in (
        f" {POLICY_SHA256}",
        f"{POLICY_SHA256} ",
        f"{POLICY_SHA256}\n",
        f"{POLICY_SHA256}\r\n",
    ):
        with pytest.raises(ValidationError):
            _settings(secret_file, poly_provider_proposal_policy_sha256=invalid)


@pytest.mark.asyncio
async def test_client_sends_only_dedicated_hmac_envelope_and_binds_response(
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")
    observed: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        observed.append(request)
        payload = json.loads(request.content)
        assert request.url == httpx.URL("http://127.0.0.1:8000/api/v1/agent/proposals")
        assert request.headers["Idempotency-Key"] == f"agent-poly:{PROPOSAL_ID}"
        assert "X-Operator-Password" not in request.headers
        assert set(payload) == {
            "decision",
            "conditions",
            "issued_at",
            "expires_at",
            "ttl_seconds",
            "snapshot_sha256",
            "policy_sha256",
        }
        assert not {
            "price",
            "size",
            "notional",
            "cancel",
            "risk_limit",
            "private_key",
        } & set(payload)
        digest = provider_proposal_request_sha256(
            PolyProviderProposalEnvelope.model_validate(payload)
        )
        assert request.headers["X-Agent-Proposal-Signature"] == provider_proposal_signature(
            secret=SECRET_TEXT.encode(),
            idempotency_key=f"agent-poly:{PROPOSAL_ID}",
            request_sha256=digest,
        )
        return httpx.Response(200, json=_success_body(request))

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        result = await _submit(client)
        await client.aclose()
    assert result.status.value == "APPLIED"
    assert result.request_sha256 == provider_proposal_request_sha256(
        proposal_envelope(
            _proposal(),
            policy_sha256=POLICY_SHA256,
        )
    )
    assert len(observed) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "code", "error_type"),
    [
        (403, "AGENT_POLICY_PIN_MISMATCH", PolyProviderProposalRejected),
        (202, "ACCEPTED_WITHOUT_CONTRACT_RESULT", PolyProviderProposalStatusUnknown),
        (409, "AGENT_PROPOSAL_STATUS_UNKNOWN", PolyProviderProposalStatusUnknown),
        (503, "AGENT_PROPOSAL_STATUS_UNKNOWN", PolyProviderProposalStatusUnknown),
    ],
)
async def test_client_distinguishes_definite_rejection_from_unknown_result(
    tmp_path: Path,
    status_code: int,
    code: str,
    error_type: type[Exception],
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"code": code, "message": "redacted"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(error_type, match=code):
            await _submit(client)


@pytest.mark.asyncio
async def test_transport_or_malformed_success_is_status_unknown(tmp_path: Path) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("deadline", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(PolyProviderProposalStatusUnknown, match="DELIVERY_UNKNOWN"):
            await _submit(client)

    def malformed(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "APPLIED"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(malformed)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(PolyProviderProposalStatusUnknown, match="RESPONSE_INVALID"):
            await _submit(client)

    def dishonest(request: httpx.Request) -> httpx.Response:
        body = _success_body(request)
        body["targets"] = []
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(dishonest)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(PolyProviderProposalStatusUnknown, match="TARGET_COVERAGE_MISMATCH"):
            await _submit(client)


@pytest.mark.asyncio
async def test_cancelled_delivery_is_status_unknown(tmp_path: Path) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")

    def cancelled(_request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError

    async with httpx.AsyncClient(transport=httpx.MockTransport(cancelled)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(PolyProviderProposalStatusUnknown, match="DELIVERY_UNKNOWN"):
            await _submit(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field_path",
    [
        ("request_sha256",),
        ("snapshot_sha256",),
        ("policy_sha256",),
        ("targets", 0, "evidence", "scan_candidate_sha256"),
        ("targets", 0, "evidence", "net_edge_evidence_sha256"),
    ],
)
@pytest.mark.parametrize(
    "invalid_hash",
    [
        f" {POLICY_SHA256}",
        f"{POLICY_SHA256} ",
        f"{POLICY_SHA256}\n",
        f"{POLICY_SHA256}\r\n",
    ],
)
async def test_response_hashes_reject_nonexact_values(
    field_path: tuple[str | int, ...],
    invalid_hash: str,
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        body = _success_body(request)
        current: object = body
        for segment in field_path[:-1]:
            current = current[segment]  # type: ignore[index]
        final = field_path[-1]
        current[final] = invalid_hash  # type: ignore[index]
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(PolyProviderProposalStatusUnknown, match="RESPONSE_INVALID"):
            await _submit(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tick",
    [
        {"ran": True, "blocked_code": "GLOBAL_GATE"},
        {"ran": False, "blocked_code": None},
        {"ran": False, "blocked_code": ""},
        {"ran": False, "blocked_code": " GLOBAL_GATE"},
    ],
)
async def test_client_rejects_contradictory_tick_evidence(
    tick: dict[str, object],
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        body = _success_body(request)
        body["tick"] = tick
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(PolyProviderProposalStatusUnknown, match="TICK_EVIDENCE_INVALID"):
            await _submit(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tokens", "expected_code"),
    [
        ({"strategy_id": "strategy-0"}, "TICK_EVIDENCE_INVALID"),
        (["not-a-token-result"], "TICK_EVIDENCE_INVALID"),
        ([{}], "TICK_EVIDENCE_INVALID"),
        ([{"strategy_id": " strategy-0"}], "TICK_EVIDENCE_INVALID"),
        ([{"strategy_id": "manual-strategy"}], "TICK_SCOPE_MISMATCH"),
    ],
)
async def test_client_rejects_malformed_or_out_of_scope_tick_tokens(
    tokens: object,
    expected_code: str,
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        body = _success_body(request)
        body["tick"]["tokens"] = tokens
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(PolyProviderProposalStatusUnknown, match=expected_code):
            await _submit(client)


@pytest.mark.asyncio
async def test_client_rejects_successful_tick_missing_running_strategy_evidence(
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        body = _success_body(request)
        body["tick"]["tokens"] = []
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(PolyProviderProposalStatusUnknown, match="TICK_EVIDENCE_INCOMPLETE"):
            await _submit(client)


@pytest.mark.asyncio
async def test_client_rejects_running_partial_result_when_tick_was_blocked(
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        body = _success_body(request, status="PARTIAL")
        body["tick"].update({"ran": False, "blocked_code": "GLOBAL_GATE"})
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(PolyProviderProposalStatusUnknown, match="RUNNING_WITHOUT_TICK"):
            await _submit(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["removed", "tick"])
async def test_client_rejects_provider_hold_that_mutates_the_portfolio(
    mutation: str,
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        body = _success_body(request, status="HOLD")
        body["targets"] = []
        body["removed"] = []
        body["tick"] = None
        if mutation == "removed":
            body["removed"] = [
                {
                    "condition_id": "old-condition",
                    "strategy_id": "old-strategy",
                    "state": "CLOSE_ONLY",
                    "code": "AGENT_HOLD_OR_TARGET_REMOVED",
                }
            ]
            body["tick"] = {"ran": True, "blocked_code": None}
        else:
            body["tick"] = {"ran": True, "blocked_code": None}
        return httpx.Response(200, json=body)

    hold = _proposal(mode=AgentMode.HOLD, targets=())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(PolyProviderProposalStatusUnknown, match="HOLD_STATUS_MISMATCH"):
            await _submit(client, hold)


@pytest.mark.asyncio
async def test_client_rejects_running_target_without_official_evidence_provenance(
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        body = _success_body(request)
        body["targets"][0]["evidence"]["provenance"] = {}
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(PolyProviderProposalStatusUnknown, match="RESPONSE_INVALID"):
            await _submit(client)


@pytest.mark.asyncio
async def test_client_rejects_running_target_without_official_order_scoring_source(
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        body = _success_body(request)
        del body["targets"][0]["evidence"]["provenance"]["official_sources"]["order_scoring"]
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(PolyProviderProposalStatusUnknown, match="RESPONSE_INVALID"):
            await _submit(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["empty_id", "inconsistent_ids"])
async def test_client_rejects_incoherent_running_strategy_evidence(
    mutation: str,
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        body = _success_body(request)
        if mutation == "empty_id":
            body["targets"][0]["strategy_id"] = ""
        else:
            body["targets"][0]["strategy_ids"] = ["strategy-0", "strategy-1"]
            body["targets"][0]["lifecycles"] = ["RUNNING", "RUNNING"]
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(PolyProviderProposalStatusUnknown, match="RESPONSE_INVALID"):
            await _submit(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "duplicate_kind",
    ["cross_target", "target_removed", "duplicate_removed"],
)
async def test_client_rejects_strategy_ids_reused_across_response_results(
    duplicate_kind: str,
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text(SECRET_TEXT, encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        body = _success_body(request)
        if duplicate_kind == "cross_target":
            body["targets"][1]["strategy_id"] = body["targets"][0]["strategy_id"]
        elif duplicate_kind == "target_removed":
            body["removed"] = [
                {
                    "condition_id": "old-condition",
                    "strategy_id": body["targets"][0]["strategy_id"],
                    "state": "CLOSE_ONLY",
                    "code": "AGENT_TARGET_REMOVED",
                }
            ]
        else:
            body["removed"] = [
                {
                    "condition_id": f"old-condition-{index}",
                    "strategy_id": "removed-strategy",
                    "state": "STOPPED",
                    "code": "AGENT_TARGET_REMOVED",
                }
                for index in range(2)
            ]
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(
            PolyProviderProposalStatusUnknown,
            match="STRATEGY_ID_COVERAGE_INVALID",
        ):
            await _submit(client)


@pytest.mark.asyncio
async def test_short_secret_file_fails_before_network(tmp_path: Path) -> None:
    secret_file = tmp_path / "proposal-secret"
    secret_file.write_text("too-short", encoding="utf-8")

    def must_not_call(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("network must not be called")

    async with httpx.AsyncClient(transport=httpx.MockTransport(must_not_call)) as http_client:
        client = PolyProviderProposalClient(_settings(secret_file), client=http_client)
        with pytest.raises(PolyProviderProposalRejected, match="SECRET_TOO_SHORT"):
            await _submit(client)
