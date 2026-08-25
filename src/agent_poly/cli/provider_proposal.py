from __future__ import annotations

import argparse
import asyncio
import json
from decimal import Decimal, InvalidOperation
from uuid import UUID

from agent_poly.adapters.poly_provider import ProviderConditionTarget, ProviderDecision
from agent_poly.application.provider_publication import PolyProviderProposalPublisher
from agent_poly.config import get_settings
from agent_poly.persistence.postgres import PostgresRepository


def _weight(value: str) -> ProviderConditionTarget:
    try:
        condition_id, raw_weight = value.split("=", 1)
        weight = Decimal(raw_weight)
    except (InvalidOperation, ValueError) as exc:
        raise argparse.ArgumentTypeError("weight must be CONDITION_ID=DECIMAL") from exc
    try:
        return ProviderConditionTarget(condition_id=condition_id, weight=weight)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Explicitly publish one already-validated Agent proposal to poly-provider. "
            "This command never runs the Agent-Poly runtime loop."
        )
    )
    parser.add_argument("--proposal-id", required=True, type=UUID)
    parser.add_argument(
        "--decision",
        required=True,
        choices=[item.value for item in ProviderDecision],
        help="Provider mode for this one-shot publication.",
    )
    parser.add_argument(
        "--weight",
        action="append",
        type=_weight,
        default=[],
        metavar="CONDITION_ID=WEIGHT",
        help="Relative weight, repeated in the proposal target order (required except HOLD).",
    )
    return parser


async def _publish(args: argparse.Namespace) -> None:
    settings = get_settings()
    repository = await PostgresRepository.connect(settings.resolved_database_url())
    publisher = PolyProviderProposalPublisher(repository=repository, settings=settings)
    try:
        result = await publisher.publish(
            proposal_id=args.proposal_id,
            decision=ProviderDecision(args.decision),
            conditions=tuple(args.weight),
        )
        print(json.dumps(result.model_dump(mode="json"), sort_keys=True))
    finally:
        await publisher.aclose()
        await repository.close()


def main() -> None:
    args = build_parser().parse_args()
    asyncio.run(_publish(args))
