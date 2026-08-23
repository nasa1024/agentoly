from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent_poly.domain.enums import AgentDecision


class AgentPlanOutput(BaseModel):
    """The complete model-controlled surface.

    Security metadata, prices, sizes, orders, limits and lifecycle actions are intentionally
    absent. Extra fields make the entire response invalid.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    decision: AgentDecision
    target_condition_ids: list[str] = Field(default_factory=list, max_length=3)
    rationale_by_condition: dict[str, str] = Field(default_factory=dict)
    portfolio_rationale: str = Field(min_length=1, max_length=4000)
    confidence: Decimal = Field(ge=0, le=1)
    risk_notes: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("target_condition_ids")
    @classmethod
    def unique_targets(cls, value: list[str]) -> list[str]:
        normalized = [item.strip() for item in value]
        if any(not item for item in normalized):
            raise ValueError("target condition IDs cannot be blank")
        if len(normalized) != len(set(normalized)):
            raise ValueError("target condition IDs must be unique")
        return normalized

    @model_validator(mode="after")
    def coherent_decision(self) -> AgentPlanOutput:
        targets = set(self.target_condition_ids)
        if self.decision is AgentDecision.HOLD and targets:
            raise ValueError("HOLD must not include targets")
        if self.decision is AgentDecision.REBALANCE and not targets:
            raise ValueError("REBALANCE requires at least one target")
        if set(self.rationale_by_condition) - targets:
            raise ValueError("rationale contains a condition that is not a target")
        return self


class ModelContractResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    contract_sha256: str
    provider: str
    model_name: str
    tool_names: tuple[str, ...]
    detail: str
