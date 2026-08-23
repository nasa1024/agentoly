from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID

from pydantic import BaseModel


def public_json(value: Any) -> Any:
    """Never coerce Decimal money into a binary JSON float."""

    if isinstance(value, BaseModel):
        return public_json(value.model_dump(mode="python"))
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat().replace("+00:00", "Z")
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(key): public_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [public_json(item) for item in value]
    return value
