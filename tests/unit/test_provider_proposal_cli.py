from __future__ import annotations

from uuid import UUID

import pytest

from agent_poly.cli.provider_proposal import build_parser

PROPOSAL_ID = "123e4567-e89b-12d3-a456-426614174000"


def test_provider_proposal_cli_accepts_only_proposal_id() -> None:
    args = build_parser().parse_args(["--proposal-id", PROPOSAL_ID])
    assert vars(args) == {"proposal_id": UUID(PROPOSAL_ID)}


@pytest.mark.parametrize(
    "override",
    [
        ["--decision", "CAUTIOUS"],
        ["--weight", "condition-a=1"],
    ],
)
def test_provider_proposal_cli_rejects_operator_mode_or_weight_override(
    override: list[str],
) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--proposal-id", PROPOSAL_ID, *override])
