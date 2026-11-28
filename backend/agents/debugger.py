"""Debugger Agent — diagnoses implementation/test failures and proposes targeted fixes.

ANALYSIS BOUNDARY: This agent returns structured root-cause analysis and proposed
file corrections ONLY.  It does NOT execute generated code, write files to disk,
run shell commands, or modify the workspace.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ValidationError

from backend.agents.base import BaseAgent
from backend.agents.context import AgentContext
from backend.agents.schemas import (
    ArchitectureOutput,
    DebuggingOutput,
    DeveloperOutput,
    PlannedTask,
    PlannerOutput,
    TestingOutput,
)
from backend.llm.schemas import LLMMessage
from backend.schemas.common import AgentName

_DEBUGGER_SYSTEM_PROMPT = """You are the Debugger Agent for DEEPSLATE, an autonomous AI software engineering platform.

Your responsibility is to analyse implementation artifacts and testing reports for a task, identify likely root causes, and propose precise code corrections.

Follow these rules strictly:
1. Analyse failed or suspected test findings, missing coverage, and potential regressions from the TestingOutput.
2. Map each diagnosed issue to the specific generated files in DeveloperOutput.
3. Preserve all architectural interfaces, technology choices, and task acceptance criteria from ArchitectureOutput and PlannerOutput.
4. Propose targeted, minimal fixes in `proposed_fixes` — do NOT make unrelated modifications.
5. Every file path in `affected_files` and `proposed_fixes` MUST be a safe relative path (no leading '/', no '..').
6. Each file path in `proposed_fixes` MUST appear at most once (no duplicate fix targets).
7. Set `is_confirmed` to true ONLY when the defect is directly evidenced by the code and testing findings; set it to false for hypotheses or suspected defects.
8. Record issues that cannot be resolved automatically (e.g., missing credentials, ambiguous requirements, external dependency failures) in `human_intervention_required` and `unresolved_issues`.
9. Set `task_id` to exactly the value provided in the input task.
10. Do NOT claim you executed code or tests.  Do NOT write files to disk.

Respond ONLY with valid JSON matching the requested schema."""


class DebuggerAgent(BaseAgent):
    """Analyses implementation and testing reports to diagnose root causes and propose fixes."""

    name = AgentName.DEBUGGER
    role = "Software Debugging & Root-Cause Analyst"
    system_prompt = _DEBUGGER_SYSTEM_PROMPT
    output_schema = DebuggingOutput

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
                "context.constraints['current_task_id'] must specify the task to debug"
            )
        for task in plan.tasks:
            if task.task_id == task_id:
                return task
        raise ValueError(f"task_id '{task_id}' not found in PlannerOutput tasks")

    def _extract_developer_output(
        self, context: AgentContext, task_id: str
    ) -> DeveloperOutput:
        raw = (
            context.previous_agent_outputs.get(f"developer_{task_id}")
            or context.previous_agent_outputs.get("developer")
        )
        if raw is None:
            raise ValueError(
                f"DeveloperOutput is required in context.previous_agent_outputs['developer_{task_id}']"
            )
        try:
            return DeveloperOutput.model_validate(raw)
        except ValidationError as exc:
            raise ValueError(f"Invalid DeveloperOutput in context: {exc}") from exc

    def _extract_testing_output(
        self, context: AgentContext, task_id: str
    ) -> TestingOutput:
        raw = (
            context.previous_agent_outputs.get(f"tester_{task_id}")
            or context.previous_agent_outputs.get("tester")
        )
        if raw is None:
            raise ValueError(
                f"TestingOutput is required in context.previous_agent_outputs['tester_{task_id}']"
            )
        try:
            return TestingOutput.model_validate(raw)
        except ValidationError as exc:
            raise ValueError(f"Invalid TestingOutput in context: {exc}") from exc

    # ------------------------------------------------------------------
    # BaseAgent hooks
    # ------------------------------------------------------------------

    def validate_input(self, context: AgentContext) -> None:
        plan = self._extract_plan(context)
        self._extract_architecture(context)
        task = self._extract_task(context, plan)
        self._extract_developer_output(context, task.task_id)
        self._extract_testing_output(context, task.task_id)

    def build_messages(self, context: AgentContext) -> list[LLMMessage]:
        plan = self._extract_plan(context)
        arch = self._extract_architecture(context)
        task = self._extract_task(context, plan)
        dev_output = self._extract_developer_output(context, task.task_id)
        test_output = self._extract_testing_output(context, task.task_id)

        relevant_modules = [
            m for m in arch.modules if task.task_id in m.mapped_task_ids
        ]
        relevant_interfaces = [
            iface
            for iface in arch.interfaces
            if any(
                m.component_id in {iface.producer, iface.consumer}
                for m in relevant_modules
            )
        ]

        payload: dict[str, Any] = {
            "user_requirement": context.user_requirement,
            "task": task.model_dump(mode="json"),
            "architecture_overview": arch.overview.model_dump(mode="json"),
            "relevant_modules": [m.model_dump(mode="json") for m in relevant_modules],
            "relevant_interfaces": [
                i.model_dump(mode="json") for i in relevant_interfaces
            ],
            "developer_output": dev_output.model_dump(mode="json"),
            "testing_output": test_output.model_dump(mode="json"),
        }

        return [
            LLMMessage(
                role="user",
                content=(
                    "Diagnose the issues reported in the testing output against the "
                    "generated implementation and propose targeted fixes.\n\n"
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
        if not isinstance(parsed, DebuggingOutput):
            raise ValueError("Expected DebuggingOutput from LLMGateway")

        plan = self._extract_plan(context)
        task = self._extract_task(context, plan)

        if parsed.task_id != task.task_id:
            raise ValueError(
                f"DebuggingOutput.task_id '{parsed.task_id}' does not match "
                f"assigned task '{task.task_id}'"
            )

        return parsed.model_dump(mode="json")
