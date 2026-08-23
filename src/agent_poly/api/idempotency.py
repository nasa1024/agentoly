from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException, status

from agent_poly.application.records import IdempotentResponse
from agent_poly.domain.types import sha256_json
from agent_poly.persistence.protocols import ControlRepository


async def execute_idempotent(
    *,
    repository: ControlRepository,
    scope: str,
    key: str,
    request_body: dict[str, Any],
    now: datetime,
    operation: Callable[[], Awaitable[IdempotentResponse]],
) -> IdempotentResponse:
    request_sha256 = sha256_json(request_body)
    try:
        existing = await repository.get_idempotent_response(
            scope=scope,
            key=key,
            request_sha256=request_sha256,
            now=now,
        )
    except RuntimeError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST",
        ) from exc
    if existing is not None:
        return existing
    response = await operation()
    await repository.put_idempotent_response(
        scope=scope,
        key=key,
        request_sha256=request_sha256,
        response=response,
        expires_at=now + timedelta(hours=24),
    )
    return response
