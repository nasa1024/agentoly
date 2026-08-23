from datetime import datetime

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agent_poly.domain.policy import SignedRotationPolicy
from tests.conftest import make_signed_policy


def test_policy_signature_binds_every_field(fixed_now: datetime) -> None:
    signed, private = make_signed_policy(fixed_now)
    assert signed.verify(private.public_key())
    tampered = SignedRotationPolicy(
        policy=signed.policy.model_copy(update={"build_sha": "tampered"}),
        signature_base64=signed.signature_base64,
    )
    assert not tampered.verify(private.public_key())
    assert not signed.verify(Ed25519PrivateKey.generate().public_key())
