"""Planner Agent — transforms natural-language requirements into a validated plan."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from backend.agents.base import BaseAgent
from backend.agents.context import AgentContext
from backend.agents.schemas import PlannerOutput
from backend.llm.schemas import LLMMessage
from backend.schemas.common import AgentName

_PLANNER_SYSTEM_PROMPT = """You are the Planner Agent for DEEPSLATE, an autonomous AI software engineering platform.

Your responsibility is to analyze a user's natural-language software request and produce a complete, structured, actionable development plan.

Follow these rules strictly:
1. Summarize the project clearly in `project_summary`.
2. Extract distinct `functional` and `technical` requirements in `requirements`.
3. Provide a concise `architecture_overview` identifying key modules, data flows, and components.
4. Break the implementation into ordered `tasks`. Every task MUST include:
   - `task_id`: unique identifier (e.g., "TASK-1", "TASK-2").
   - `task_title`: concise imperative title.
   - `description`: detailed implementation instructions.
   - `dependencies`: list of prerequisite `task_id` values (must form a valid DAG with no cycles or unknown IDs).
   - `expected_files`: concrete file paths to be created or modified.
   - `acceptance_criteria`: at least one verifiable condition proving task completion.
   - `priority`: one of "critical", "high", "medium", "low".
   - `estimated_complexity`: one of "low", "medium", "high".
5. Identify technical or scope `risks`.
6. List any ambiguities or missing specifications in `unresolved_questions` (especially when the request is brief or underspecified).

Respond ONLY with valid JSON matching the requested schema."""


class PlannerAgent(BaseAgent):
    """Analyzes user requirements and produces a validated ``PlannerOutput``."""

    name = AgentName.PLANNER
    role = "Software Requirements Analyst & Project Planner"
    system_prompt = _PLANNER_SYSTEM_PROMPT
    output_schema = PlannerOutput

    def validate_input(self, context: AgentContext) -> None:
        if not context.user_requirement or not context.user_requirement.strip():
            raise ValueError("User requirement must not be empty")

    def build_messages(self, context: AgentContext) -> list[LLMMessage]:
        parts = [f"User Software Requirement:\n{context.user_requirement.strip()}"]
        if context.constraints:
            # Exclude internal routing keys if present, or pass relevant constraints
            relevant = {
                k: v
                for k, v in context.constraints.items()
                if k not in {"model_preference", "provider", "temperature", "max_tokens", "timeout_seconds"}
            }
            if relevant:
                parts.append(f"Project Constraints:\n{relevant}")
        return [LLMMessage(role="user", content="\n\n".join(parts))]

    def post_process(
        self,
        parsed: BaseModel | None,
        raw_content: str,
        context: AgentContext,
    ) -> dict[str, Any]:
        if not isinstance(parsed, PlannerOutput):
            raise ValueError("Expected PlannerOutput from LLMGateway")

        ordered = parsed.ordered_tasks()
        normalized = parsed.model_copy(update={"tasks": ordered})
        return normalized.model_dump(mode="json")
