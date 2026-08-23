from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from deepagents import (
    FilesystemPermission,
    GeneralPurposeSubagentProfile,
    HarnessProfile,
    create_deep_agent,
    register_harness_profile,
)
from deepagents.backends import StateBackend
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain.agents.structured_output import ToolStrategy
from langchain_core.language_models.chat_models import BaseChatModel

from agent_poly.agent.prompts import SYSTEM_PROMPT
from agent_poly.agent.schemas import AgentPlanOutput

EXCLUDED_TOOLS = frozenset(
    {
        "ls",
        "read_file",
        "write_file",
        "edit_file",
        "delete",
        "glob",
        "grep",
        "execute",
        "task",
        "write_todos",
    }
)


@dataclass(frozen=True, slots=True)
class HarnessContract:
    profile_key: str
    excluded_tools: frozenset[str]
    recursion_limit: int = 8
    model_call_limit: int = 2


def register_bounded_profile(*, model_name: str) -> HarnessContract:
    profile_key = f"openai:{model_name}"
    register_harness_profile(
        profile_key,
        HarnessProfile(
            excluded_tools=EXCLUDED_TOOLS,
            excluded_middleware=frozenset({"SummarizationMiddleware"}),
            general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
        ),
    )
    return HarnessContract(profile_key=profile_key, excluded_tools=EXCLUDED_TOOLS)


def create_bounded_agent(*, model: BaseChatModel, model_name: str) -> tuple[Any, HarnessContract]:
    contract = register_bounded_profile(model_name=model_name)
    graph = create_deep_agent(
        model=model,
        tools=[],
        system_prompt=SYSTEM_PROMPT,
        middleware=[ModelCallLimitMiddleware(run_limit=2, exit_behavior="error")],
        subagents=[],
        skills=None,
        memory=None,
        permissions=[
            FilesystemPermission(
                operations=["read", "write"],
                paths=["/**"],
                mode="deny",
            )
        ],
        backend=StateBackend(),
        response_format=ToolStrategy(schema=AgentPlanOutput, handle_errors=True),
        checkpointer=None,
        store=None,
        name="agent-poly-market-selector",
    )
    return graph, contract


def assert_harness_contract(contract: HarnessContract) -> None:
    if contract.recursion_limit != 8 or contract.model_call_limit != 2:
        raise RuntimeError("AGENT_HARNESS_LIMIT_MISMATCH")
    if not EXCLUDED_TOOLS.issubset(contract.excluded_tools):
        raise RuntimeError("AGENT_HARNESS_TOOL_EXCLUSION_MISMATCH")
