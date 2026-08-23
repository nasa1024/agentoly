from __future__ import annotations

import base64
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import Field, field_validator, model_validator

from agent_poly.domain.models import DecimalModel
from agent_poly.domain.types import canonical_json, decimal_value, require_utc, sha256_json


class RotationPolicyV1(DecimalModel):
    schema_version: str = "rotation-policy-v1"
    policy_id: str
    build_sha: str
    decision_policy_hash: str
    risk_policy_hash: str
    model_contract_hash: str
    valid_from: datetime
    valid_until: datetime
    base_capital_pusd: Decimal = Decimal("50")
    max_agent_exposure_pusd: Decimal = Decimal("200")
    initial_cash_pusd: Decimal = Decimal("200")
    max_intraday_loss_pusd: Decimal = Decimal("20")
    max_total_exposure_pusd: Decimal = Decimal("200")
    max_market_exposure_pusd: Decimal = Decimal("50")
    max_event_group_exposure_pusd: Decimal = Decimal("100")
    max_active_markets: int = Field(default=3, ge=1, le=3)
    min_interval_minutes: int = Field(default=45, ge=45)
    max_adjustments_per_job: int = Field(default=3, ge=1, le=3)
    min_midpoint: Decimal = Decimal("0.10")
    max_midpoint: Decimal = Decimal("0.90")
    min_absolute_improvement_pusd: Decimal = Decimal("2")
    min_relative_improvement: Decimal = Decimal("0.25")
    reentry_cooldown_hours: int = Field(default=24, ge=24)

    @field_validator("valid_from", "valid_until")
    @classmethod
    def times_utc(cls, value: datetime, info: object) -> datetime:
        return require_utc(value, field=getattr(info, "field_name", "timestamp"))

    @field_validator(
        "base_capital_pusd",
        "max_agent_exposure_pusd",
        "initial_cash_pusd",
        "max_intraday_loss_pusd",
        "max_total_exposure_pusd",
        "max_market_exposure_pusd",
        "max_event_group_exposure_pusd",
        "min_midpoint",
        "max_midpoint",
        "min_absolute_improvement_pusd",
        "min_relative_improvement",
        mode="before",
    )
    @classmethod
    def decimal_fields(cls, value: Decimal, info: object) -> Decimal:
        result = decimal_value(value, field=getattr(info, "field_name", "decimal"))
        if result <= 0:
            raise ValueError("policy money and threshold values must be positive")
        return result

    @model_validator(mode="after")
    def exposure_hierarchy(self) -> RotationPolicyV1:
        if self.valid_until <= self.valid_from:
            raise ValueError("policy valid_until must be after valid_from")
        if self.base_capital_pusd > self.max_market_exposure_pusd:
            raise ValueError("base capital exceeds market exposure")
        if self.max_market_exposure_pusd > self.max_event_group_exposure_pusd:
            raise ValueError("market exposure exceeds event-group exposure")
        if self.max_event_group_exposure_pusd > self.max_total_exposure_pusd:
            raise ValueError("event-group exposure exceeds total exposure")
        if self.max_agent_exposure_pusd > self.max_total_exposure_pusd:
            raise ValueError("agent exposure exceeds total exposure")
        if self.initial_cash_pusd < self.max_total_exposure_pusd:
            raise ValueError("initial cash must cover total exposure")
        return self

    def canonical_bytes(self) -> bytes:
        return canonical_json(self.model_dump(mode="python"))

    def sha256(self) -> str:
        return sha256_json(self.model_dump(mode="python"))


class SignedRotationPolicy(DecimalModel):
    policy: RotationPolicyV1
    signature_base64: str

    def verify(self, public_key: Ed25519PublicKey) -> bool:
        try:
            signature = base64.b64decode(self.signature_base64, validate=True)
            public_key.verify(signature, self.policy.canonical_bytes())
        except (InvalidSignature, ValueError):
            return False
        return True


def sign_policy(policy: RotationPolicyV1, private_key: Ed25519PrivateKey) -> SignedRotationPolicy:
    signature = private_key.sign(policy.canonical_bytes())
    return SignedRotationPolicy(
        policy=policy,
        signature_base64=base64.b64encode(signature).decode("ascii"),
    )


def load_public_key(path: Path) -> Ed25519PublicKey:
    key = serialization.load_pem_public_key(path.read_bytes())
    if not isinstance(key, Ed25519PublicKey):
        raise TypeError("rotation policy public key must be Ed25519")
    return key


def load_private_key(path: Path) -> Ed25519PrivateKey:
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise TypeError("rotation policy private key must be Ed25519")
    return key
