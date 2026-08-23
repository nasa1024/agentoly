from __future__ import annotations

import hmac
import re
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException, Request, status

from agent_poly.api.dependencies import get_settings
from agent_poly.config import Settings

IDEMPOTENCY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
ACTOR_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")


@dataclass(frozen=True, slots=True)
class MutationIdentity:
    idempotency_key: str
    actor: str
    request_id: str | None


def require_mutation_identity(
    request: Request,
    settings: Settings = Depends(get_settings),
    control_token: str | None = Header(default=None, alias="X-Agent-Poly-Control-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: str = Header(default="operator-bff", alias="X-Agent-Poly-Actor"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> MutationIdentity:
    origin = request.headers.get("origin")
    if origin is not None and origin.rstrip("/") != settings.frontend_origin.rstrip("/"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="ORIGIN_DENIED")
    if control_token is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="CONTROL_TOKEN_REQUIRED")
    try:
        expected = Settings.read_secret(settings.control_token_file, name="control token")
    except RuntimeError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail="CONTROL_TOKEN_UNAVAILABLE"
        ) from exc
    if not hmac.compare_digest(control_token.encode(), expected.encode()):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="CONTROL_TOKEN_INVALID")
    if idempotency_key is None or not IDEMPOTENCY_PATTERN.fullmatch(idempotency_key):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="IDEMPOTENCY_KEY_INVALID")
    if not ACTOR_PATTERN.fullmatch(actor):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="ACTOR_INVALID")
    return MutationIdentity(
        idempotency_key=idempotency_key,
        actor=actor,
        request_id=request_id[:128] if request_id else None,
    )
