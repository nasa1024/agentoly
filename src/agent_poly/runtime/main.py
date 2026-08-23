from __future__ import annotations

import asyncio
import logging

from agent_poly.adapters.polymarket_public import PolymarketPublicClient
from agent_poly.config import get_settings
from agent_poly.domain.policy import load_public_key
from agent_poly.persistence.postgres import PostgresRepository
from agent_poly.runtime.service import serve_runtime


async def _main() -> None:
    settings = get_settings()
    if settings.policy_public_key_file is None:
        raise RuntimeError("policy public key file is required")
    public_key = load_public_key(settings.policy_public_key_file)
    repository = await PostgresRepository.connect(settings.resolved_database_url())
    scanner = PolymarketPublicClient(
        base_url=settings.polymarket_clob_base_url,
        max_pages=settings.market_scan_max_pages,
        book_concurrency=settings.market_scan_book_concurrency,
    )
    try:
        await serve_runtime(
            repository=repository,
            scanner=scanner,
            settings=settings,
            public_key=public_key,
        )
    finally:
        await scanner.close()
        await repository.close()


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_main())
