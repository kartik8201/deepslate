"""Tester Agent — evaluates implementation artifacts against acceptance criteria.

ANALYSIS BOUNDARY: This agent returns a structured testing report ONLY.
It does NOT execute generated code, run shell commands, install packages,
or make any changes to the workspace.  All findings are based on static
analysis of the provided artifacts by the LLM.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ValidationError

from backend.agents.base import BaseAgent
from backend.agents.context import AgentContext
from backend.agents.schemas import (
    DeveloperOutput,
    PlannedTask,
    PlannerOutput,
    TestingOutput,
)
from backend.llm.schemas import LLMMessage
from backend.schemas.common import AgentName

_TESTER_SYSTEM_PROMPT = """You are the Tester Agent for DEEPSLATE, an autonomous AI software engineering platform.

Your responsibility is to evaluate generated implementation artifacts against the task's acceptance criteria and produce a structured testing report.

Follow these rules strictly:
1. Analyse ONLY the provided generated file contents — do not assume any runtime behaviour not evident from the code.
2. For each acceptance criterion in the task, determine whether the implementation plausibly satisfies it.
3. Propose concrete, well-named test cases (unit, integration, contract, regression, or security) that would verify each criterion.
4. Identify missing coverage — acceptance criteria not addressed by any proposed test.
5. Identify suspected defects — specific code patterns or omissions that likely violate a criterion.
6. Identify potential regressions — changes that may break previously working behaviour in dependency tasks.
7. Set `is_verified` to true ONLY for findings directly evidenced by the provided code.  Set it to false for inferences.
8. Set `overall_assessment` to:
   - "pass"  — all criteria appear satisfied and no critical defects found.
   - "fail"  — one or more critical/high defects found, or critical criteria are not covered.
   - "needs_review" — uncertain coverage or medium/low severity issues remain.
9. Set `task_id` to exactly the value provided in the input task.
10. All test_name values in `test_cases` MUST be unique.
11. Do NOT claim any tests were actually executed.  This is static analysis only.

Respond ONLY with valid JSON matching the requested schema."""


class TesterAgent(BaseAgent):
    """Analyses implementation artifacts and produces a structured ``TestingOutput``."""

    name = AgentName.TESTER
    role = "Software Quality Analyst"
    system_prompt = _TESTER_SYSTEM_PROMPT
    output_schema = TestingOutput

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

    def _extract_task(self, context: AgentContext, plan: PlannerOutput) -> PlannedTask:
        task_id = context.constraints.get("current_task_id")
        if not task_id:
            raise ValueError(
                "context.constraints['current_task_id'] must specify the task to test"
            )
        for task in plan.tasks:
            if task.task_id == task_id:
                return task
        raise ValueError(f"task_id '{task_id}' not found in PlannerOutput tasks")

    def _extract_developer_output(
        self, context: AgentContext, task_id: str
    ) -> DeveloperOutput | None:
        """Return the DeveloperOutput for this task from previous_agent_outputs, if present."""
        key = f"developer_{task_id}"
        raw = context.previous_agent_outputs.get(key)
        if raw is None:
            return None
        try:
            return DeveloperOutput.model_validate(raw)
        except ValidationError:
            return None

    # ------------------------------------------------------------------
    # BaseAgent hooks
    # ------------------------------------------------------------------

    def validate_input(self, context: AgentContext) -> None:
        plan = self._extract_plan(context)
        task = self._extract_task(context, plan)

        # DeveloperOutput is optional — the tester may run before developer output
        # is stored, but we warn via the prompt if no implementation is present.
        # No hard failure here so the agent can still generate proposed test cases.
        _ = task  # accessed to validate task_id exists in plan

    def build_messages(self, context: AgentContext) -> list[LLMMessage]:
        plan = self._extract_plan(context)
        task = self._extract_task(context, plan)
        dev_output = self._extract_developer_output(context, task.task_id)

        # Collect dependency developer outputs for regression analysis
        dependency_outputs: dict[str, Any] = {}
        for dep_id in task.dependencies:
            dep_key = f"developer_{dep_id}"
            if dep_key in context.previous_agent_outputs:
                dep_raw = context.previous_agent_outputs[dep_key]
                dependency_outputs[dep_id] = {
                    "summary": dep_raw.get("implementation_summary", ""),
                    "files": [f["path"] for f in dep_raw.get("generated_files", [])],
                }

        # Serialise generated files for analysis (content included for static analysis)
        generated_files_payload: list[dict[str, Any]] = []
        if dev_output is not None:
            for gf in dev_output.generated_files:
                generated_files_payload.append(
                    {
                        "path": gf.path,
                        "language": gf.language,
                        "purpose": gf.purpose,
                        "content": gf.content,
                    }
                )

        payload: dict[str, Any] = {
            "user_requirement": context.user_requirement,
            "task": task.model_dump(mode="json"),
            "implementation_available": dev_output is not None,
            "generated_files": generated_files_payload,
            "dependency_outputs": dependency_outputs,
        }

        note = (
            ""
            if dev_output is not None
            else "\n\nNOTE: No DeveloperOutput was found for this task. "
            "Propose test cases based on the acceptance criteria alone and set overall_assessment to 'needs_review'."
        )

        return [
            LLMMessage(
                role="user",
                content=(
                    "Evaluate the following implementation artifacts against the task's "
                    "acceptance criteria and produce a structured testing report." + note
                    + "\n\n"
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
        if not isinstance(parsed, TestingOutput):
            raise ValueError("Expected TestingOutput from LLMGateway")

        plan = self._extract_plan(context)
        task = self._extract_task(context, plan)

        # Enforce task_id matches the assigned task
        if parsed.task_id != task.task_id:
            raise ValueError(
                f"TestingOutput.task_id '{parsed.task_id}' does not match "
                f"assigned task '{task.task_id}'"
            )

        return parsed.model_dump(mode="json")
