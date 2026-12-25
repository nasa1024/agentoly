from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    WithJsonSchema,
    field_validator,
    model_validator,
)

from agent_poly.domain.enums import AgentMode


def _parse_decimal_string(value: Any) -> Decimal:
    """Keep the tool schema portable while retaining exact Decimal validation internally."""

    if isinstance(value, Decimal):
        return value
    if not isinstance(value, str):
        raise ValueError("must be a decimal string")
    try:
        return Decimal(value)
    except Exception as exc:
        raise ValueError("must be a valid decimal string") from exc


ModelDecimal = Annotated[
    Decimal,
    BeforeValidator(_parse_decimal_string),
    WithJsonSchema({"type": "string", "description": "A base-10 decimal string"}),
]


class AgentPlanOutput(BaseModel):
    """The complete model-controlled surface.

    The model selects sustained modeled-reward-band-eligible two-sided maker liquidity; that local
    label is not official scoring or income proof. Fills are inventory and risk events rather than
    a success metric, and zero fills are valid. Security metadata, prices, sizes, orders, limits,
    hedges, and lifecycle actions are intentionally absent. Extra fields make the entire response
    invalid.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    mode: AgentMode
    target_condition_ids: list[str] = Field(default_factory=list, max_length=3)
    relative_weights: list[ModelDecimal] = Field(default_factory=list, max_length=3)
    portfolio_rationale: str = Field(min_length=1, max_length=4000)
    confidence: ModelDecimal

    @field_validator("target_condition_ids")
    @classmethod
    def unique_targets(cls, value: list[str]) -> list[str]:
        normalized = [item.strip() for item in value]
        if any(not item for item in normalized):
            raise ValueError("target condition IDs cannot be blank")
        if len(normalized) != len(set(normalized)):
            raise ValueError("target condition IDs must be unique")
        return normalized

    @field_validator("confidence")
    @classmethod
    def valid_confidence(cls, value: Decimal) -> Decimal:
        if not value.is_finite() or value < 0 or value > 1:
            raise ValueError("confidence must be finite and between zero and one")
        return value

    @model_validator(mode="after")
    def coherent_mode_and_weights(self) -> AgentPlanOutput:
        if self.mode is AgentMode.HOLD:
            if self.target_condition_ids or self.relative_weights:
                raise ValueError("HOLD must not include targets or relative weights")
            return self
        if not self.target_condition_ids:
            raise ValueError("NORMAL/CAUTIOUS requires at least one target")
        if len(self.relative_weights) != len(self.target_condition_ids):
            raise ValueError("relative weights must match target order and length")
        if any(
            not weight.is_finite() or weight <= 0 or weight > 1 for weight in self.relative_weights
        ):
            raise ValueError("relative weights must be finite, greater than zero, and at most one")
        if sum(self.relative_weights, Decimal("0")) != Decimal("1"):
            raise ValueError("relative weights must sum exactly to one")
        return self


class ModelContractResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    contract_sha256: str
    provider: str
    model_name: str
    tool_names: tuple[str, ...]
    detail: str
