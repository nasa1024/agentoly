from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from agent_poly.api.main import create_app
from agent_poly.config import Environment, Settings
from agent_poly.persistence.memory import InMemoryRepository
from tests.conftest import make_candidate, make_snapshot


def client_bundle(tmp_path: Path, fixed_now):
    token_file = tmp_path / "control-token"
    token_file.write_text("test-control-token\n", encoding="utf-8")
    settings = Settings(
        env=Environment.TEST,
        control_token_file=token_file,
        frontend_origin="http://127.0.0.1:3820",
        build_sha="test-build",
    )
    repository = InMemoryRepository()
    snapshot = make_snapshot(fixed_now, make_candidate(fixed_now))
    repository.snapshot = snapshot
    repository.markets = {item.condition_id: item for item in snapshot.candidates}
    app = create_app(settings=settings, repository=repository)
    return TestClient(app), repository


def mutation_headers(key: str = "test-key-0001") -> dict[str, str]:
    return {
        "X-Agent-Poly-Control-Token": "test-control-token",
        "Idempotency-Key": key,
        "X-Agent-Poly-Actor": "integration-test",
        "Origin": "http://127.0.0.1:3820",
    }


def test_openapi_has_v2_surface_and_no_manual_order_endpoint(tmp_path, fixed_now) -> None:
    client, _ = client_bundle(tmp_path, fixed_now)
    with client:
        response = client.get("/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    assert "/api/v2/agent/run" in paths
    assert "/api/v2/risk/kill-switch" in paths
    assert "/api/v2/orders/intents" not in paths
    assert all(path.startswith("/api/v2/") for path in paths)


def test_health_is_honest_about_shadow_and_live_capability(tmp_path, fixed_now) -> None:
    client, _ = client_bundle(tmp_path, fixed_now)
    with client:
        payload = client.get("/api/v2/health").json()
    assert payload["status"] == "ok"
    assert payload["mode"] == "SHADOW"
    assert payload["live_capability"] is False


def test_market_money_is_returned_as_decimal_strings(tmp_path, fixed_now) -> None:
    client, _ = client_bundle(tmp_path, fixed_now)
    with client:
        response = client.get("/api/v2/markets")
    assert response.status_code == 200
    assert response.json()[0]["midpoint"] == "0.50"
    assert response.json()[0]["expected_daily_pusd"] == "5"


def test_agent_run_requires_token_origin_and_idempotency(tmp_path, fixed_now) -> None:
    client, _ = client_bundle(tmp_path, fixed_now)
    with client:
        assert (
            client.post("/api/v2/agent/run", json={"confirmation": "QUEUE AGENT JOB"}).status_code
            == 401
        )
        bad_origin = client.post(
            "/api/v2/agent/run",
            json={"confirmation": "QUEUE AGENT JOB"},
            headers={**mutation_headers(), "Origin": "https://attacker.invalid"},
        )
        assert bad_origin.status_code == 403
        missing_idempotency = mutation_headers()
        missing_idempotency.pop("Idempotency-Key")
        assert (
            client.post(
                "/api/v2/agent/run",
                json={"confirmation": "QUEUE AGENT JOB"},
                headers=missing_idempotency,
            ).status_code
            == 400
        )


def test_agent_run_is_durable_and_idempotent(tmp_path, fixed_now) -> None:
    client, repository = client_bundle(tmp_path, fixed_now)
    with client:
        first = client.post(
            "/api/v2/agent/run",
            json={"confirmation": "QUEUE AGENT JOB"},
            headers=mutation_headers(),
        )
        second = client.post(
            "/api/v2/agent/run",
            json={"confirmation": "QUEUE AGENT JOB"},
            headers=mutation_headers(),
        )
    assert first.status_code == second.status_code == 202
    assert first.json() == second.json()
    assert len(repository.jobs) == 1
    assert repository.audits[0]["action"] == "agent.job.queue"


def test_kill_switch_engage_is_revision_bound_and_clear_fails_closed(tmp_path, fixed_now) -> None:
    client, repository = client_bundle(tmp_path, fixed_now)
    with client:
        engaged = client.post(
            "/api/v2/risk/kill-switch",
            json={
                "action": "engage",
                "expected_revision": 0,
                "reason": "operator safety test",
                "confirmation": "ENGAGE KILL SWITCH",
            },
            headers=mutation_headers("kill-key-0001"),
        )
        stale_revision = client.post(
            "/api/v2/risk/kill-switch",
            json={
                "action": "engage",
                "expected_revision": 0,
                "reason": "stale revision",
                "confirmation": "ENGAGE KILL SWITCH",
            },
            headers=mutation_headers("kill-key-0002"),
        )
        clear = client.post(
            "/api/v2/risk/kill-switch",
            json={
                "action": "clear",
                "expected_revision": 1,
                "reason": "attempt without evidence",
                "confirmation": "CLEAR KILL SWITCH",
            },
            headers=mutation_headers("kill-key-0003"),
        )
    assert engaged.status_code == 200
    assert engaged.json()["state"]["engaged"] is True
    assert stale_revision.status_code == 409
    assert clear.status_code == 409
    assert "PNL_NOT_AUTHORITATIVE" in clear.json()["blockers"]
    assert repository.kill_switch.engaged is True


def test_public_settings_never_expose_secret_paths_or_tokens(tmp_path, fixed_now) -> None:
    client, _ = client_bundle(tmp_path, fixed_now)
    with client:
        payload = client.get("/api/v2/settings/public").json()
    serialized = str(payload).lower()
    assert "token" not in serialized
    assert "secret" not in serialized
    assert "database" not in serialized
