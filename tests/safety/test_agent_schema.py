from decimal import Decimal

import pytest
from pydantic import ValidationError

from agent_poly.agent.schemas import AgentPlanOutput
from agent_poly.domain.enums import AgentMode


def test_model_schema_uses_portable_decimal_strings_without_lookaround() -> None:
    schema = AgentPlanOutput.model_json_schema()
    rendered = str(schema)
    assert "(?=" not in rendered
    assert "(?!" not in rendered
    assert "(?<=" not in rendered
    assert "(?<!" not in rendered
    assert schema["properties"]["relative_weights"]["items"]["type"] == "string"
    assert schema["properties"]["confidence"]["type"] == "string"
    assert set(schema["properties"]) == {
        "mode",
        "target_condition_ids",
        "relative_weights",
        "portfolio_rationale",
        "confidence",
    }
    assert "zero fills are valid" in schema["description"]


def test_decimal_strings_are_parsed_exactly() -> None:
    output = AgentPlanOutput(
        mode=AgentMode.NORMAL,
        target_condition_ids=["a", "b"],
        relative_weights=["0.25", "0.75"],
        portfolio_rationale="selection",
        confidence="0.625",
    )
    assert output.relative_weights == [Decimal("0.25"), Decimal("0.75")]
    assert output.confidence == Decimal("0.625")


def test_json_numbers_are_rejected_for_decimal_fields() -> None:
    with pytest.raises(ValidationError, match="decimal string"):
        AgentPlanOutput.model_validate_json(
            '{"mode":"NORMAL","target_condition_ids":["a"],'
            '"relative_weights":[1],"portfolio_rationale":"selection","confidence":"0.5"}'
        )


def test_agent_schema_forbids_prices_sizes_orders_and_limits() -> None:
    with pytest.raises(ValidationError, match="extra_forbidden"):
        AgentPlanOutput(
            mode=AgentMode.NORMAL,
            target_condition_ids=["a"],
            relative_weights=[Decimal("1")],
            portfolio_rationale="selection",
            confidence=Decimal("0.5"),
            price="0.50",
        )


@pytest.mark.parametrize(
    "execution_field",
    [
        "price",
        "absolute_quantity",
        "cancel_order_id",
        "risk_limit",
        "private_key",
        "hedge_quantity",
        "replacement_order",
    ],
)
def test_agent_schema_cannot_control_provider_execution(execution_field: str) -> None:
    payload = {
        "mode": "NORMAL",
        "target_condition_ids": ["a"],
        "relative_weights": ["1"],
        "portfolio_rationale": "Select sustained reward liquidity.",
        "confidence": "0.5",
        execution_field: "untrusted-model-value",
    }

    with pytest.raises(ValidationError, match="extra_forbidden"):
        AgentPlanOutput.model_validate(payload)


@pytest.mark.parametrize("mode", [AgentMode.NORMAL, AgentMode.CAUTIOUS])
def test_zero_fills_do_not_invalidate_a_liquidity_selection(mode: AgentMode) -> None:
    output = AgentPlanOutput(
        mode=mode,
        target_condition_ids=["a"],
        relative_weights=["1"],
        portfolio_rationale=(
            "Maintain reward-eligible resting liquidity; zero fills are acceptable."
        ),
        confidence="0.7",
    )

    assert output.target_condition_ids == ["a"]
    assert "fill" not in AgentPlanOutput.model_fields
    assert "filled_notional" not in AgentPlanOutput.model_fields


def test_hold_cannot_smuggle_targets() -> None:
    with pytest.raises(ValidationError, match="HOLD"):
        AgentPlanOutput(
            mode=AgentMode.HOLD,
            target_condition_ids=["a"],
            relative_weights=[],
            portfolio_rationale="hold but target",
            confidence=Decimal("0"),
        )


def test_targets_are_unique_and_limited() -> None:
    with pytest.raises(ValidationError, match="unique"):
        AgentPlanOutput(
            mode=AgentMode.NORMAL,
            target_condition_ids=["a", "a"],
            relative_weights=[Decimal("0.5"), Decimal("0.5")],
            portfolio_rationale="duplicate",
            confidence=Decimal("0.5"),
        )
    with pytest.raises(ValidationError, match="too_long"):
        AgentPlanOutput(
            mode=AgentMode.NORMAL,
            target_condition_ids=["a", "b", "c", "d"],
            relative_weights=[Decimal("0.25")] * 4,
            portfolio_rationale="too many",
            confidence=Decimal("0.5"),
        )


@pytest.mark.parametrize("weight", [Decimal("NaN"), Decimal("Infinity"), Decimal("0")])
def test_weights_must_be_finite_positive_and_exact(weight: Decimal) -> None:
    with pytest.raises(ValidationError, match="finite"):
        AgentPlanOutput(
            mode=AgentMode.CAUTIOUS,
            target_condition_ids=["a"],
            relative_weights=[weight],
            portfolio_rationale="invalid weight",
            confidence=Decimal("0.5"),
        )

    with pytest.raises(ValidationError, match="sum exactly"):
        AgentPlanOutput(
            mode=AgentMode.NORMAL,
            target_condition_ids=["a", "b"],
            relative_weights=[Decimal("0.4"), Decimal("0.5")],
            portfolio_rationale="invalid sum",
            confidence=Decimal("0.5"),
        )


def test_legacy_model_reported_fields_are_rejected() -> None:
    with pytest.raises(ValidationError, match="extra_forbidden"):
        AgentPlanOutput(
            mode=AgentMode.HOLD,
            target_condition_ids=[],
            relative_weights=[],
            portfolio_rationale="hold",
            confidence=Decimal("0"),
            rationale_by_condition={},
            risk_notes=[],
        )
