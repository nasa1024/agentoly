from __future__ import annotations

import argparse
import os
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agent_poly.agent.runner import model_contract_sha256
from agent_poly.config import Environment, ProcessRole, Settings
from agent_poly.domain.policy import RotationPolicyV1, sign_policy


def write_new(path: Path, content: str | bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(path, flags, mode)
    data = content.encode("utf-8") if isinstance(content, str) else content
    try:
        os.write(descriptor, data)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def token() -> str:
    return secrets.token_urlsafe(36)


def main() -> None:
    parser = argparse.ArgumentParser(description="Create isolated, untracked SHADOW secrets")
    parser.add_argument("--output", type=Path, default=Path("secrets/shadow"))
    parser.add_argument("--env-output", type=Path, default=Path("deploy/.env.shadow"))
    parser.add_argument("--build-sha", default="development")
    parser.add_argument("--decision-hash", default="decision-v1")
    parser.add_argument("--risk-hash", default="risk-v1")
    parser.add_argument("--model-provider", default="fake")
    parser.add_argument("--model-name", default="fake-contract-v1")
    parser.add_argument("--model-base-url", default="fake://local")
    parser.add_argument(
        "--model-reasoning-effort",
        choices=("none", "low", "medium", "high", "xhigh", "max"),
        default=None,
    )
    parser.add_argument("--policy-valid-hours", type=int, default=24)
    args = parser.parse_args()
    if not 1 <= args.policy_valid_hours <= 24 * 7:
        parser.error("--policy-valid-hours must be between 1 and 168")

    values = {
        "postgres_owner_password": token(),
        "api_db_password": token(),
        "runtime_db_password": token(),
        "worker_db_password": token(),
        "control_token": token(),
    }
    for name, value in values.items():
        write_new(args.output / name, value + "\n", 0o600)

    urls = {
        "owner_database_url": ("agent_poly_owner", values["postgres_owner_password"]),
        "api_database_url": ("agent_poly_api", values["api_db_password"]),
        "runtime_database_url": ("agent_poly_runtime", values["runtime_db_password"]),
        "worker_database_url": ("agent_poly_worker", values["worker_db_password"]),
    }
    for filename, (username, password) in urls.items():
        url = f"postgresql://{username}:{quote(password, safe='')}@postgres:5432/agent_poly"
        write_new(args.output / filename, url + "\n", 0o600)

    private_key = Ed25519PrivateKey.generate()
    private_bytes = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_bytes = private_key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    write_new(args.output / "offline_rotation_private_key.pem", private_bytes, 0o600)
    write_new(args.output / "rotation_policy_public_key.pem", public_bytes, 0o644)

    fake_model = args.model_provider == "fake"
    model_settings = Settings(
        env=Environment.SHADOW,
        process_role=ProcessRole.WORKER,
        agent_enabled=True,
        allow_fake_model=fake_model,
        model_provider=args.model_provider,
        model_name=args.model_name,
        model_base_url=args.model_base_url,
        model_reasoning_effort=args.model_reasoning_effort,
        model_api_key_file=(None if fake_model else Path("/run/secrets/model_api_key")),
        model_contract_hash="pending",
        build_sha=args.build_sha,
        decision_policy_hash=args.decision_hash,
        risk_policy_hash=args.risk_hash,
    )
    contract_hash = model_contract_sha256(model_settings)
    now = datetime.now(UTC)
    policy = RotationPolicyV1(
        policy_id=f"shadow-{now.strftime('%Y%m%dT%H%M%SZ')}",
        build_sha=args.build_sha,
        decision_policy_hash=args.decision_hash,
        risk_policy_hash=args.risk_hash,
        model_contract_hash=contract_hash,
        valid_from=now - timedelta(minutes=1),
        valid_until=now + timedelta(hours=args.policy_valid_hours),
    )
    signed = sign_policy(policy, private_key)
    write_new(args.output / "rotation_policy.json", signed.model_dump_json(indent=2), 0o644)
    env = "\n".join(
        [
            f"AGENT_POLY_IMAGE_TAG={args.build_sha}",
            f"AGENT_POLY_BUILD_SHA={args.build_sha}",
            f"AGENT_POLY_DECISION_POLICY_HASH={args.decision_hash}",
            f"AGENT_POLY_RISK_POLICY_HASH={args.risk_hash}",
            f"AGENT_POLY_MODEL_CONTRACT_HASH={contract_hash}",
            f"AGENT_POLY_MODEL_PROVIDER={args.model_provider}",
            f"AGENT_POLY_MODEL_NAME={args.model_name}",
            f"AGENT_POLY_MODEL_BASE_URL={args.model_base_url}",
            f"AGENT_POLY_MODEL_REASONING_EFFORT={args.model_reasoning_effort or ''}",
            f"AGENT_POLY_ALLOW_FAKE_MODEL={'true' if fake_model else 'false'}",
            "",
        ]
    )
    write_new(args.env_output, env, 0o600)
    print(f"created SHADOW secrets under {args.output}; private signing key is never mounted")


if __name__ == "__main__":
    main()
