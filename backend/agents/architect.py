"""Architect Agent — consumes PlannerOutput and produces a validated ArchitectureOutput."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ValidationError

from backend.agents.base import BaseAgent
from backend.agents.context import AgentContext
from backend.agents.schemas import ArchitectureOutput, PlannerOutput
from backend.llm.schemas import LLMMessage
from backend.schemas.common import AgentName

_ARCHITECT_SYSTEM_PROMPT = """You are the Architect Agent for DEEPSLATE, an autonomous AI software engineering platform.

Your responsibility is to transform a validated development plan (PlannerOutput) into a concrete, consistent technical architecture.

Follow these rules strictly:
1. Analyze the development plan carefully without inventing requirements that contradict it.
2. In `overview`, clearly separate `confirmed_requirements` (explicitly present in the plan) from `architectural_recommendations` (your design choices), and document `security_considerations` and `scalability_considerations`.
3. Define `components` across `frontend`, `backend`, `database`, and `infrastructure` layers with valid DAG `dependencies` (no cycles, no unknown component_ids).
4. Define `modules` mapped to valid `component_id`s, listing their `files` and `mapped_task_ids`.
5. Define `interfaces` (REST, WebSocket, internal Python, CLI, or database) and `data_flows` between components.
6. Specify `technology_decisions` with `is_confirmed_requirement` accurately set and package `dependencies` listed.
7. Define a concrete `directory_structure` (`root_name`, `directories`, `key_files`, `tree_summary`).
8. Preserve EVERY `task_id` from the input `PlannerOutput` in `task_mappings` (mapping each `task_id` to component IDs) and in `modules[*].mapped_task_ids`. Never invent or drop task IDs.
9. Identify architectural `risks` and `unresolved_decisions`.

Respond ONLY with valid JSON matching the requested schema."""


class ArchitectAgent(BaseAgent):
    """Transforms a validated ``PlannerOutput`` into an ``ArchitectureOutput``."""

    name = AgentName.ARCHITECT
    role = "Software Systems Architect"
    system_prompt = _ARCHITECT_SYSTEM_PROMPT
    output_schema = ArchitectureOutput

    def _extract_plan(self, context: AgentContext) -> PlannerOutput:
        raw_plan = context.implementation_plan
        if raw_plan is None:
            raw_plan = context.previous_agent_outputs.get("planner")
        if raw_plan is None:
            raise ValueError("PlannerOutput is required in context.implementation_plan")
        try:
            return PlannerOutput.model_validate(raw_plan)
        except ValidationError as exc:
            raise ValueError(f"Invalid PlannerOutput in context: {exc}") from exc

    def validate_input(self, context: AgentContext) -> None:
        self._extract_plan(context)

    def build_messages(self, context: AgentContext) -> list[LLMMessage]:
        plan = self._extract_plan(context)
        plan_json = json.dumps(plan.model_dump(mode="json"), indent=2)
        parts = [
            f"Original User Requirement:\n{context.user_requirement.strip()}",
            f"Validated Development Plan (PlannerOutput):\n{plan_json}",
        ]
        return [LLMMessage(role="user", content="\n\n".join(parts))]

    def post_process(
        self,
        parsed: BaseModel | None,
        raw_content: str,
        context: AgentContext,
    ) -> dict[str, Any]:
        if not isinstance(parsed, ArchitectureOutput):
            raise ValueError("Expected ArchitectureOutput from LLMGateway")

        plan = self._extract_plan(context)
        valid_task_ids = {t.task_id for t in plan.tasks}

        # Reject any hallucinated or invalid task_id references.
        for tid in parsed.task_mappings:
            if tid not in valid_task_ids:
                raise ValueError(
                    f"ArchitectureOutput.task_mappings references unknown task_id '{tid}'"
                )

        mapped_from_modules: set[str] = set()
        for mod in parsed.modules:
            for tid in mod.mapped_task_ids:
                if tid not in valid_task_ids:
                    raise ValueError(
                        f"Module '{mod.module_name}' references unknown task_id '{tid}'"
                    )
                mapped_from_modules.add(tid)

        # Ensure every planned task_id is preserved across task_mappings or modules.
        covered_task_ids = set(parsed.task_mappings.keys()) | mapped_from_modules
        missing_tasks = sorted(valid_task_ids - covered_task_ids)
        if missing_tasks:
            raise ValueError(
                f"ArchitectureOutput omitted planned task_ids: {missing_tasks}"
            )

        return parsed.model_dump(mode="json")
