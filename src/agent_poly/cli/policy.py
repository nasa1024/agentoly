from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agent_poly.domain.policy import (
    RotationPolicyV1,
    SignedRotationPolicy,
    load_private_key,
    load_public_key,
    sign_policy,
)


def _write_new(path: Path, data: bytes, *, mode: int) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(path, flags, mode)
    try:
        os.write(descriptor, data)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def generate_keys(private_path: Path, public_path: Path) -> None:
    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    _write_new(private_path, private_pem, mode=0o600)
    try:
        _write_new(public_path, public_pem, mode=0o644)
    except Exception as exc:
        # Never delete/overwrite automatically; tell the operator which private file exists.
        raise RuntimeError(
            f"public key write failed; private key remains at {private_path}"
        ) from exc


def sign_file(policy_path: Path, private_path: Path, output_path: Path) -> None:
    policy = RotationPolicyV1.model_validate_json(policy_path.read_text(encoding="utf-8"))
    signed = sign_policy(policy, load_private_key(private_path))
    _write_new(output_path, signed.model_dump_json(indent=2).encode("utf-8"), mode=0o644)


def verify_file(signed_path: Path, public_path: Path) -> bool:
    signed = SignedRotationPolicy.model_validate_json(signed_path.read_text(encoding="utf-8"))
    return signed.verify(load_public_key(public_path))


def main() -> None:
    parser = argparse.ArgumentParser(description="Offline Agent-Poly rotation policy utility")
    subparsers = parser.add_subparsers(dest="command", required=True)
    keys = subparsers.add_parser("generate-keys")
    keys.add_argument("--private", type=Path, required=True)
    keys.add_argument("--public", type=Path, required=True)
    sign = subparsers.add_parser("sign")
    sign.add_argument("--policy", type=Path, required=True)
    sign.add_argument("--private", type=Path, required=True)
    sign.add_argument("--output", type=Path, required=True)
    verify = subparsers.add_parser("verify")
    verify.add_argument("--signed", type=Path, required=True)
    verify.add_argument("--public", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "generate-keys":
        generate_keys(args.private, args.public)
    elif args.command == "sign":
        sign_file(args.policy, args.private, args.output)
    else:
        valid = verify_file(args.signed, args.public)
        print(json.dumps({"valid": valid}))
        raise SystemExit(0 if valid else 1)
