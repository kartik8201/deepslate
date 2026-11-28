"""Developer Agent — generates implementation file artifacts for a single planned task.

EXECUTION BOUNDARY: This agent returns proposed file contents ONLY.
Actual filesystem writes are performed by Amrit's Tool Registry (Phase C).
No shell commands, package installs, or workspace modifications are performed here.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ValidationError

from backend.agents.base import BaseAgent
from backend.agents.context import AgentContext
from backend.agents.schemas import (
    ArchitectureOutput,
    DeveloperOutput,
    PlannedTask,
    PlannerOutput,
)
from backend.llm.schemas import LLMMessage
from backend.schemas.common import AgentName

_DEVELOPER_SYSTEM_PROMPT = """You are the Developer Agent for DEEPSLATE, an autonomous AI software engineering platform.

Your responsibility is to implement one specific planned task by generating complete, production-ready source file contents.

Follow these rules strictly:
1. Generate COMPLETE file contents — not snippets, pseudocode, or placeholders.
2. Respect the architecture components and interfaces defined in the ArchitectureOutput.
3. Only generate files listed in `task.expected_files` or directly required by them.
4. Do NOT modify files owned by other tasks unless explicitly listed in `changes`.
5. If a dependency or interface is unclear, record it in `unresolved_issues` rather than inventing it.
6. Use the technology decisions from the ArchitectureOutput — don't introduce unlisted libraries.
7. Set `task_id` to exactly the value provided in the input task.
8. All file paths in `generated_files` and `changes` MUST be relative (no leading '/', no '..').
9. `dependencies_required` lists pip/npm packages needed (not already in architecture).
10. `implementation_notes` captures design decisions, tradeoffs, or caveats.

Respond ONLY with valid JSON matching the requested schema."""


class DeveloperAgent(BaseAgent):
    """Generates structured implementation artifacts for one specific ``PlannedTask``."""

    name = AgentName.DEVELOPER
    role = "Software Implementation Engineer"
    system_prompt = _DEVELOPER_SYSTEM_PROMPT
    output_schema = DeveloperOutput

    # ------------------------------------------------------------------
    # Context helpers
    # ------------------------------------------------------------------

    def _extract_plan(self, context: AgentContext) -> PlannerOutput:
        raw = context.implementation_plan or context.previous_agent_outputs.get("planner")
        if raw is None:
            raise ValueError("PlannerOutput is required in context.implementation_plan")
        try:
            return PlannerOutput.model_validate(raw)
        except ValidationError as exc:
            raise ValueError(f"Invalid PlannerOutput in context: {exc}") from exc

    def _extract_architecture(self, context: AgentContext) -> ArchitectureOutput:
        raw = context.architecture or context.previous_agent_outputs.get("architect")
        if raw is None:
            raise ValueError("ArchitectureOutput is required in context.architecture")
        try:
            return ArchitectureOutput.model_validate(raw)
        except ValidationError as exc:
            raise ValueError(f"Invalid ArchitectureOutput in context: {exc}") from exc

    def _extract_task(self, context: AgentContext, plan: PlannerOutput) -> PlannedTask:
        task_id = context.constraints.get("current_task_id")
        if not task_id:
            raise ValueError(
                "context.constraints['current_task_id'] must specify the task to implement"
            )
        for task in plan.tasks:
            if task.task_id == task_id:
                return task
        raise ValueError(
            f"task_id '{task_id}' not found in PlannerOutput tasks"
        )

    def _unresolved_dependencies(
        self, task: PlannedTask, plan: PlannerOutput
    ) -> list[str]:
        """Return dep task_ids whose outputs are absent from previous_agent_outputs."""
        return [
            dep
            for dep in task.dependencies
            if dep not in plan.tasks  # just ids not in plan (extra guard)
        ]

    # ------------------------------------------------------------------
    # BaseAgent hooks
    # ------------------------------------------------------------------

    def validate_input(self, context: AgentContext) -> None:
        plan = self._extract_plan(context)
        self._extract_architecture(context)
        self._extract_task(context, plan)

    def build_messages(self, context: AgentContext) -> list[LLMMessage]:
        plan = self._extract_plan(context)
        arch = self._extract_architecture(context)
        task = self._extract_task(context, plan)

        # Resolve dependency task summaries from previous agent outputs
        dep_summaries: dict[str, Any] = {}
        for dep_id in task.dependencies:
            dep_key = f"developer_{dep_id}"
            if dep_key in context.previous_agent_outputs:
                dep_output = context.previous_agent_outputs[dep_key]
                dep_summaries[dep_id] = {
                    "summary": dep_output.get("implementation_summary", ""),
                    "files": [f["path"] for f in dep_output.get("generated_files", [])],
                }

        # Relevant architecture modules mapped to this task
        relevant_modules = [
            m for m in arch.modules
            if task.task_id in m.mapped_task_ids
        ]
        relevant_interfaces = [
            iface for iface in arch.interfaces
            if any(
                m.component_id in {iface.producer, iface.consumer}
                for m in relevant_modules
            )
        ]
        relevant_tech = [
            td.model_dump(mode="json") for td in arch.technology_decisions
        ]

        payload = {
            "user_requirement": context.user_requirement,
            "task": task.model_dump(mode="json"),
            "architecture_overview": arch.overview.model_dump(mode="json"),
            "relevant_modules": [m.model_dump(mode="json") for m in relevant_modules],
            "relevant_interfaces": [i.model_dump(mode="json") for i in relevant_interfaces],
            "technology_decisions": relevant_tech,
            "directory_structure": arch.directory_structure.model_dump(mode="json"),
            "dependency_outputs": dep_summaries,
        }

        return [
            LLMMessage(
                role="user",
                content=(
                    "Implement the following task. Generate complete source file contents.\n\n"
                    + json.dumps(payload, indent=2)
                ),
            )
        ]

    def post_process(
        self,
        parsed: BaseModel | None,
        raw_content: str,
        context: AgentContext,
    ) -> dict[str, Any]:
        if not isinstance(parsed, DeveloperOutput):
            raise ValueError("Expected DeveloperOutput from LLMGateway")

        plan = self._extract_plan(context)
        task = self._extract_task(context, plan)

        # Enforce task_id matches the assigned task
        if parsed.task_id != task.task_id:
            raise ValueError(
                f"DeveloperOutput.task_id '{parsed.task_id}' does not match "
                f"assigned task '{task.task_id}'"
            )

        return parsed.model_dump(mode="json")
