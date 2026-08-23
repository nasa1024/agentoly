from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from agent_poly import __version__
from agent_poly.api.dependencies import ApiContainer
from agent_poly.api.routes import control, read
from agent_poly.config import Settings, get_settings
from agent_poly.persistence.postgres import PostgresRepository
from agent_poly.persistence.protocols import ControlRepository


def create_app(
    *, settings: Settings | None = None, repository: ControlRepository | None = None
) -> FastAPI:
    resolved_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owns = repository is None
        resolved_repository = repository or await PostgresRepository.connect(
            resolved_settings.resolved_database_url()
        )
        app.state.container = ApiContainer(
            settings=resolved_settings,
            repository=resolved_repository,
            owns_repository=owns,
        )
        try:
            yield
        finally:
            if owns:
                close = getattr(resolved_repository, "close", None)
                if close is not None:
                    await close()

    app = FastAPI(
        title="Agent-Poly Control API",
        version=__version__,
        description="SHADOW-only deterministic control plane; no manual order endpoint.",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[resolved_settings.frontend_origin],
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=[
            "Content-Type",
            "Idempotency-Key",
            "X-Agent-Poly-Control-Token",
            "X-Agent-Poly-Actor",
            "X-Request-Id",
        ],
    )
    app.include_router(read.router, prefix="/api/v2")
    app.include_router(control.router, prefix="/api/v2")
    return app


app = create_app()


def run() -> None:
    settings = get_settings()
    logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO))
    uvicorn.run(
        "agent_poly.api.main:app",
        host=settings.api_host,
        port=settings.api_port,
        access_log=True,
        proxy_headers=False,
    )
