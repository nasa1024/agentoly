from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool
from langchain_openai import ChatOpenAI
from pydantic import PrivateAttr

from agent_poly.config import Settings


class ProviderCallLimitExceeded(RuntimeError):
    pass


def _tool_name(tool: Any) -> str:
    if isinstance(tool, BaseTool):
        return tool.name
    if isinstance(tool, dict):
        function = tool.get("function")
        if isinstance(function, dict) and isinstance(function.get("name"), str):
            return function["name"]
        if isinstance(tool.get("name"), str):
            return tool["name"]
    if isinstance(tool, type):
        return tool.__name__
    name = getattr(tool, "name", None)
    if isinstance(name, str):
        return name
    return type(tool).__name__


class GuardedChatOpenAI(ChatOpenAI):
    """ChatOpenAI with an actual provider-attempt and tool-surface circuit breaker."""

    _actual_calls: int = PrivateAttr(default=0)
    _observed_tool_surfaces: list[tuple[str, ...]] = PrivateAttr(default_factory=list)
    _allowed_tool_names: frozenset[str] = PrivateAttr(default=frozenset({"AgentPlanOutput"}))

    @property
    def actual_calls(self) -> int:
        return self._actual_calls

    @property
    def observed_tool_surfaces(self) -> tuple[tuple[str, ...], ...]:
        return tuple(self._observed_tool_surfaces)

    def reset_job_budget(self) -> None:
        self._actual_calls = 0
        self._observed_tool_surfaces.clear()

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | BaseTool],
        *,
        tool_choice: str | None = None,
        strict: bool | None = None,
        parallel_tool_calls: bool | None = None,
        response_format: Any = None,
        **kwargs: Any,
    ) -> Any:
        names = tuple(sorted({_tool_name(tool) for tool in tools}))
        self._observed_tool_surfaces.append(names)
        unexpected = set(names) - self._allowed_tool_names
        if unexpected:
            raise RuntimeError(f"AGENT_TOOL_SURFACE_VIOLATION:{','.join(sorted(unexpected))}")
        return super().bind_tools(
            tools,
            tool_choice=tool_choice,
            strict=strict,
            parallel_tool_calls=parallel_tool_calls,
            response_format=response_format,
            **kwargs,
        )

    def _reserve_actual_call(self) -> None:
        if self._actual_calls >= 2:
            raise ProviderCallLimitExceeded("ACTUAL_PROVIDER_CALL_LIMIT_EXCEEDED")
        self._actual_calls += 1

    def _generate(self, *args: Any, **kwargs: Any) -> Any:
        self._reserve_actual_call()
        return super()._generate(*args, **kwargs)

    async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
        self._reserve_actual_call()
        return await super()._agenerate(*args, **kwargs)


class FakeContractModel(GuardedChatOpenAI):
    """Explicit SHADOW acceptance model; it never represents a real-provider pass."""

    @staticmethod
    def _output(messages: list[BaseMessage]) -> dict[str, Any]:
        content = messages[-1].content if messages else "{}"
        try:
            payload = json.loads(content if isinstance(content, str) else "{}")
            candidates = payload.get("candidates") or []
            targets = [str(item["condition_id"]) for item in candidates[:3]]
        except (json.JSONDecodeError, KeyError, TypeError):
            targets = []
        weights_by_count = {
            0: [],
            1: ["1"],
            2: ["0.5", "0.5"],
            3: ["0.333333333333333333", "0.333333333333333333", "0.333333333333333334"],
        }
        return {
            "mode": "CAUTIOUS" if targets else "HOLD",
            "target_condition_ids": targets,
            "relative_weights": weights_by_count[len(targets)],
            "portfolio_rationale": (
                "Deterministic SHADOW contract probe."
                if targets
                else "No candidates in deterministic SHADOW contract probe."
            ),
            "confidence": "0.5" if targets else "0",
        }

    def _result(self, messages: list[BaseMessage]) -> ChatResult:
        self._reserve_actual_call()
        message = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "AgentPlanOutput",
                    "args": self._output(messages),
                    "id": "fake-contract-call",
                    "type": "tool_call",
                }
            ],
            usage_metadata={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        )
        return ChatResult(generations=[ChatGeneration(message=message)])

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        del stop, run_manager, kwargs
        return self._result(messages)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        del stop, run_manager, kwargs
        return self._result(messages)


class ModelFactory:
    @staticmethod
    def create(settings: Settings) -> BaseChatModel:
        provider = settings.model_provider.strip().lower()
        if provider == "fake":
            if not settings.allow_fake_model:
                raise RuntimeError("fake model requires explicit allow_fake_model")
            return FakeContractModel(
                model=settings.model_name,
                base_url="http://127.0.0.1:9/v1",
                api_key="fake-not-a-secret",
                max_retries=0,
                max_tokens=settings.model_max_output_tokens,
            )
        if provider not in {"openai_compatible", "deepseek"}:
            raise RuntimeError(
                "unsupported model provider; configure openai_compatible, deepseek, or fake"
            )
        api_key = Settings.read_secret(settings.model_api_key_file, name="model API key")
        # DeepSeek and Kimi are intentionally routed through the same guarded OpenAI-compatible
        # transport. A provider-specific adapter may not bypass the bind_tools or actual-call
        # circuit breakers.
        return GuardedChatOpenAI(
            model=settings.model_name,
            base_url=settings.model_base_url,
            api_key=api_key,
            temperature=0,
            timeout=settings.model_timeout_seconds,
            max_retries=0,
            max_tokens=settings.model_max_output_tokens,
            reasoning_effort=settings.model_reasoning_effort,
            use_responses_api=False,
            streaming=False,
        )
