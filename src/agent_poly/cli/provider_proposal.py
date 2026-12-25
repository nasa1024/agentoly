from __future__ import annotations

import argparse
import asyncio
import json
from uuid import UUID

from agent_poly.application.provider_publication import PolyProviderProposalPublisher
from agent_poly.config import get_settings
from agent_poly.persistence.postgres import PostgresRepository


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Explicitly publish one already-validated Agent proposal to poly-provider. "
            "This command never runs the Agent-Poly runtime loop."
        )
    )
    parser.add_argument("--proposal-id", required=True, type=UUID)
    return parser


async def _publish(args: argparse.Namespace) -> None:
    settings = get_settings()
    repository = await PostgresRepository.connect(settings.resolved_database_url())
    publisher = PolyProviderProposalPublisher(repository=repository, settings=settings)
    try:
        result = await publisher.publish(
            proposal_id=args.proposal_id,
        )
        print(json.dumps(result.model_dump(mode="json"), sort_keys=True))
    finally:
        await publisher.aclose()
        await repository.close()


def main() -> None:
    args = build_parser().parse_args()
    asyncio.run(_publish(args))
