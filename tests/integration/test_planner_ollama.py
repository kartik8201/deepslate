"""Real integration test for PlannerAgent + LLMGateway + local Ollama (qwen2.5-coder:7b).

Run independently with:
    .venv\\Scripts\\pytest.exe tests/integration/test_planner_ollama.py -v -s
"""

from __future__ import annotations

from collections import deque
from uuid import uuid4

from backend.agents.context import AgentContext
from backend.agents.planner import PlannerAgent
from backend.agents.schemas import PlannerOutput
from backend.config import get_settings
from backend.llm.gateway import LLMGateway
from backend.schemas.common import AgentName, TaskStatus


async def test_planner_agent_real_ollama_integration() -> None:
    """Execute one real PlannerAgent run against local Ollama qwen2.5-coder:7b."""
    settings = get_settings()
    gateway = LLMGateway.from_settings(settings)
    agent = PlannerAgent(gateway=gateway)

    context = AgentContext(
        task_id=uuid4(),
        project_id=uuid4(),
        workspace_id="ws-integration-ollama",
        agent_run_id=uuid4(),
        user_requirement=(
            "Build a RESTful URL shortener API using FastAPI and SQLite with SQLAlchemy. "
            "Include endpoints to create a short URL, redirect to the original URL, "
            "and retrieve click count analytics, plus pytest unit tests."
        ),
        current_state=TaskStatus.PLANNING,
        constraints={
            "provider": "ollama",
            "model_preference": "ollama/qwen2.5-coder:7b",
            "temperature": 0.2,
            "timeout_seconds": 180,
        },
    )

    result = await agent.execute(context)

    print("\n--- PlannerAgent + Ollama Integration Report ---")
    print(f"Ollama URL        : {settings.ollama_base_url}")
    print(f"Success           : {result.success}")
    print(f"Error             : {result.error}")
    print(f"Provider          : {result.metadata.provider}")
    print(f"Model             : {result.metadata.model}")
    print(f"Latency (ms)      : {result.metadata.latency_ms}")
    print(f"Finish Reason     : {result.metadata.finish_reason}")
    print(
        f"Token Usage       : prompt={result.usage.prompt_tokens}, "
        f"completion={result.usage.completion_tokens}, "
        f"total={result.usage.total_tokens}"
    )

    assert result.success is True, f"PlannerAgent failed: {result.error}"
    assert result.agent_name == AgentName.PLANNER
    assert result.metadata.provider == "ollama"
    assert result.metadata.model is not None
    assert "qwen2.5-coder:7b" in result.metadata.model

    # 8. Validate returned PlannerOutput
    plan = PlannerOutput.model_validate(result.output)
    print(f"Task Count        : {len(plan.tasks)}")
    print("Structured Output : VALID (PlannerOutput)")

    # 9. Verify generated tasks contain all required fields
    assert len(plan.tasks) >= 1
    for task in plan.tasks:
        assert task.task_id.strip()
        assert task.task_title.strip()
        assert task.description.strip()
        assert isinstance(task.dependencies, list)
        assert isinstance(task.expected_files, list)
        assert len(task.acceptance_criteria) >= 1
        assert task.priority in {"critical", "high", "medium", "low"}
        assert task.estimated_complexity in {"low", "medium", "high"}

    # 10. Verify dependencies reference existing task IDs
    valid_ids = {t.task_id for t in plan.tasks}
    for task in plan.tasks:
        for dep in task.dependencies:
            assert dep != task.task_id, f"Self-dependency on {task.task_id}"
            assert dep in valid_ids, f"Unknown dependency '{dep}' in {task.task_id}"

    # 11. Verify generated dependency graph is acyclic (Kahn's topological check)
    adj: dict[str, list[str]] = {t.task_id: [] for t in plan.tasks}
    in_degree: dict[str, int] = {t.task_id: 0 for t in plan.tasks}
    for task in plan.tasks:
        for dep in task.dependencies:
            adj[dep].append(task.task_id)
            in_degree[task.task_id] += 1

    queue = deque(tid for tid, deg in in_degree.items() if deg == 0)
    visited = 0
    while queue:
        cur = queue.popleft()
        visited += 1
        for nxt in adj[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    assert visited == len(plan.tasks), "Cycle detected in generated task dependency graph"

    ordered = plan.ordered_tasks()
    assert len(ordered) == len(plan.tasks)
    print("DAG Validation    : VALID (acyclic)")
    print(f"Ordered Task IDs  : {[t.task_id for t in ordered]}")
    print("--------------------------------------------------")
