from __future__ import annotations

from dataclasses import dataclass

from fastapi import Request

from agent_poly.config import Settings
from agent_poly.persistence.protocols import ControlRepository


@dataclass(frozen=True, slots=True)
class ApiContainer:
    settings: Settings
    repository: ControlRepository
    owns_repository: bool = False


def get_container(request: Request) -> ApiContainer:
    return request.app.state.container


def get_repository(request: Request) -> ControlRepository:
    return get_container(request).repository


def get_settings(request: Request) -> Settings:
    return get_container(request).settings
