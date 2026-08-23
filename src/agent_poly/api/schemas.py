from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AgentRunRequest(ApiModel):
    confirmation: Literal["QUEUE AGENT JOB"]


class StrategyLifecycleRequest(ApiModel):
    action: Literal["pause", "close_only"]
    expected_revision: int = Field(ge=0)
    confirmation: Literal["CHANGE STRATEGY LIFECYCLE"]


class KillSwitchRequest(ApiModel):
    action: Literal["engage", "clear"]
    expected_revision: int = Field(ge=0)
    reason: str = Field(min_length=3, max_length=500)
    confirmation: str = Field(min_length=1, max_length=64)
