from __future__ import annotations

import asyncio
from pathlib import Path

from agent_poly.config import get_settings
from agent_poly.persistence.postgres import PostgresRepository


async def _migrate() -> None:
    settings = get_settings()
    repository = await PostgresRepository.connect(settings.resolved_database_url())
    try:
        await repository.apply_migrations(Path("/app/migrations"))
    finally:
        await repository.close()


def main() -> None:
    asyncio.run(_migrate())
