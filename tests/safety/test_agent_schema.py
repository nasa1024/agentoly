from decimal import Decimal

import pytest
from pydantic import ValidationError

from agent_poly.agent.schemas import AgentPlanOutput
from agent_poly.domain.enums import AgentDecision


def test_agent_schema_forbids_prices_sizes_orders_and_limits() -> None:
    with pytest.raises(ValidationError, match="extra_forbidden"):
        AgentPlanOutput(
            decision=AgentDecision.REBALANCE,
            target_condition_ids=["a"],
            rationale_by_condition={"a": "candidate"},
            portfolio_rationale="selection",
            confidence=Decimal("0.5"),
            risk_notes=[],
            price="0.50",
        )


def test_hold_cannot_smuggle_targets() -> None:
    with pytest.raises(ValidationError, match="HOLD"):
        AgentPlanOutput(
            decision=AgentDecision.HOLD,
            target_condition_ids=["a"],
            portfolio_rationale="hold but target",
            confidence=Decimal("0"),
        )


def test_targets_are_unique_and_limited() -> None:
    with pytest.raises(ValidationError, match="unique"):
        AgentPlanOutput(
            decision=AgentDecision.REBALANCE,
            target_condition_ids=["a", "a"],
            portfolio_rationale="duplicate",
            confidence=Decimal("0.5"),
        )
    with pytest.raises(ValidationError, match="too_long"):
        AgentPlanOutput(
            decision=AgentDecision.REBALANCE,
            target_condition_ids=["a", "b", "c", "d"],
            portfolio_rationale="too many",
            confidence=Decimal("0.5"),
        )
