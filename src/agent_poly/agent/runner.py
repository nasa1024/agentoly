from __future__ import annotations

import asyncio
import email.utils
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import deepagents
import openai
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage

from agent_poly.agent.harness import assert_harness_contract, create_bounded_agent
from agent_poly.agent.model_factory import GuardedChatOpenAI
from agent_poly.agent.prompts import (
    PROMPT_VERSION,
    build_selection_prompt,
    selection_objective_document,
    system_prompt_sha256,
)
from agent_poly.agent.schemas import AgentPlanOutput
from agent_poly.application.records import AgentJob, AgentProposalRecord
from agent_poly.config import Environment, Settings
from agent_poly.domain.types import sha256_json, utc_now


@dataclass(frozen=True, slots=True)
class AgentFailure:
    reason: str
    cooldown_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class AgentRunResult:
    proposal: AgentProposalRecord | None
    failure: AgentFailure | None

    def __post_init__(self) -> None:
        if (self.proposal is None) == (self.failure is None):
            raise ValueError("run result must contain exactly one of proposal or failure")


def model_contract_document(settings: Settings) -> dict[str, Any]:
    from urllib.parse import urlsplit

    parsed = urlsplit(settings.model_base_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return {
        "schema": "agent-poly-model-contract-v1",
        "deepagents_version": deepagents.__version__,
        "provider": settings.model_provider,
        "model_name": settings.model_name,
        "reasoning_effort": settings.model_reasoning_effort,
        "base_url_origin": origin,
        "prompt_version": PROMPT_VERSION,
        "system_prompt_sha256": system_prompt_sha256(),
        "selection_objective": selection_objective_document(),
        "response_schema": AgentPlanOutput.model_json_schema(),
        "limits": {
            "actual_provider_calls": 2,
            "graph_recursion": 8,
            "job_timeout_seconds": 90,
            "input_bytes": 32768,
            "output_tokens": settings.model_max_output_tokens,
        },
        "fallback": None,
        "sdk_retries": 0,
    }


def model_contract_sha256(settings: Settings) -> str:
    return sha256_json(model_contract_document(settings))


class AgentRunner:
    def __init__(self, *, settings: Settings, model: BaseChatModel) -> None:
        self._settings = settings
        self._model = model
        actual_contract = model_contract_sha256(settings)
        if settings.env is Environment.SHADOW and settings.model_contract_hash != actual_contract:
            raise RuntimeError("CONFIGURED_MODEL_CONTRACT_HASH_MISMATCH")
        self._graph, self._contract = create_bounded_agent(
            model=model,
            model_name=settings.model_name,
        )
        assert_harness_contract(self._contract)

    async def run(self, job: AgentJob) -> AgentRunResult:
        if isinstance(self._model, GuardedChatOpenAI):
            self._model.reset_job_budget()
        try:
            prompt = build_selection_prompt(job.snapshot)
            async with asyncio.timeout(90):
                result = await self._graph.ainvoke(
                    {"messages": [HumanMessage(content=prompt)]},
                    config={
                        "recursion_limit": 8,
                        "metadata": {
                            "agent_job_id": str(job.job_id),
                            "snapshot_sha256": job.snapshot_sha256,
                        },
                    },
                )
            output = result.get("structured_response")
            if not isinstance(output, AgentPlanOutput):
                output = AgentPlanOutput.model_validate(output)
            if any(
                item not in {c.condition_id for c in job.snapshot.candidates}
                for item in output.target_condition_ids
            ):
                raise ValueError("AGENT_TARGET_NOT_IN_SNAPSHOT")
            now = utc_now()
            usage = self._extract_usage(result)
            proposal = AgentProposalRecord(
                proposal_id=uuid4(),
                job_id=job.job_id,
                mode=output.mode,
                target_condition_ids=tuple(output.target_condition_ids),
                relative_weights=tuple(output.relative_weights),
                portfolio_rationale=output.portfolio_rationale,
                confidence=output.confidence,
                snapshot_sha256=job.snapshot_sha256,
                model_contract_sha256=model_contract_sha256(self._settings),
                provider=self._settings.model_provider,
                model_name=self._settings.model_name,
                input_tokens=usage.get("input_tokens"),
                output_tokens=usage.get("output_tokens"),
                generated_at=now,
                expires_at=now + timedelta(seconds=self._settings.proposal_ttl_seconds),
            )
            return AgentRunResult(proposal=proposal, failure=None)
        except Exception as exc:
            return AgentRunResult(proposal=None, failure=classify_failure(exc, now=utc_now()))

    @staticmethod
    def _extract_usage(result: dict[str, Any]) -> dict[str, int]:
        messages = result.get("messages") or []
        for message in reversed(messages):
            usage = getattr(message, "usage_metadata", None)
            if usage:
                return {
                    "input_tokens": int(usage.get("input_tokens", 0)),
                    "output_tokens": int(usage.get("output_tokens", 0)),
                }
        return {}


def _retry_after_seconds(exc: Exception, now: datetime) -> int:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {}) if response is not None else {}
    raw = headers.get("retry-after") if headers else None
    if raw:
        try:
            return max(1, min(int(raw), 24 * 60 * 60))
        except ValueError:
            try:
                parsed = email.utils.parsedate_to_datetime(raw).astimezone(UTC)
                return max(1, min(int((parsed - now).total_seconds()), 24 * 60 * 60))
            except (TypeError, ValueError, OverflowError):
                pass
    return 30 * 60


def classify_failure(exc: Exception, *, now: datetime) -> AgentFailure:
    name = type(exc).__name__
    if isinstance(exc, openai.RateLimitError):
        seconds = _retry_after_seconds(exc, now)
        return AgentFailure("PROVIDER_RATE_LIMIT", now + timedelta(seconds=seconds))
    if isinstance(exc, (openai.APITimeoutError, openai.APIConnectionError, TimeoutError)):
        return AgentFailure("PROVIDER_TIMEOUT_OR_CONNECTION", now + timedelta(minutes=30))
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and status >= 500:
        return AgentFailure("PROVIDER_5XX", now + timedelta(minutes=30))
    if name == "ModelCallLimitExceededError":
        return AgentFailure("MODEL_CALL_LIMIT_EXCEEDED")
    if name == "GraphRecursionError":
        return AgentFailure("GRAPH_RECURSION_LIMIT_EXCEEDED")
    reason = str(exc) or name
    return AgentFailure(f"AGENT_RUN_REJECTED:{name}:{reason[:300]}")
