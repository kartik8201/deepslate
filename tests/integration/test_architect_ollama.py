"""Real integration test for PlannerAgent -> ArchitectAgent + local Ollama (qwen2.5-coder:7b).

Run independently with:
    .venv\\Scripts\\pytest.exe tests/integration/test_architect_ollama.py -v -s
"""

from __future__ import annotations

from uuid import uuid4

from backend.agents.architect import ArchitectAgent
from backend.agents.context import AgentContext
from backend.agents.planner import PlannerAgent
from backend.agents.schemas import ArchitectureOutput, PlannerOutput
from backend.config import get_settings
from backend.llm.gateway import LLMGateway
from backend.schemas.common import AgentName, TaskStatus


async def test_architect_agent_real_ollama_integration() -> None:
    """Run PlannerAgent then ArchitectAgent against real local Ollama qwen2.5-coder:7b."""
    settings = get_settings()
    gateway = LLMGateway.from_settings(settings)
    planner = PlannerAgent(gateway=gateway)
    architect = ArchitectAgent(gateway=gateway)

    requirement = (
        "Build a minimal FastAPI notes service with SQLite persistence using SQLAlchemy "
        "to create and list notes, plus pytest unit tests."
    )
    project_id = uuid4()
    task_id = uuid4()

    # Step 1: Generate real PlannerOutput
    planner_context = AgentContext(
        task_id=task_id,
        project_id=project_id,
        workspace_id="ws-integration-ollama",
        agent_run_id=uuid4(),
        user_requirement=requirement,
        current_state=TaskStatus.PLANNING,
        constraints={
            "provider": "ollama",
            "model_preference": "ollama/qwen2.5-coder:7b",
            "temperature": 0.2,
            "timeout_seconds": 240,
        },
    )

    planner_result = await planner.execute(planner_context)
    assert planner_result.success is True, f"PlannerAgent failed: {planner_result.error}"
    plan = PlannerOutput.model_validate(planner_result.output)

    # Step 2: Pass actual PlannerOutput into ArchitectAgent via AgentContext
    architect_context = AgentContext(
        task_id=task_id,
        project_id=project_id,
        workspace_id="ws-integration-ollama",
        agent_run_id=uuid4(),
        user_requirement=requirement,
        current_state=TaskStatus.ARCHITECTING,
        implementation_plan=planner_result.output,
        previous_agent_outputs={"planner": planner_result.output},
        constraints={
            "provider": "ollama",
            "model_preference": "ollama/qwen2.5-coder:7b",
            "temperature": 0.2,
            "timeout_seconds": 240,
        },
    )

    arch_result = await architect.execute(architect_context)

    print("\n--- ArchitectAgent + Ollama Integration Report ---")
    print(f"Ollama URL           : {settings.ollama_base_url}")
    print(
        f"Planner              : success={planner_result.success}, "
        f"tasks={len(plan.tasks)}, latency_ms={planner_result.metadata.latency_ms}, "
        f"tokens={planner_result.usage.total_tokens}"
    )
    print(f"Architect Success    : {arch_result.success}")
    print(f"Architect Error      : {arch_result.error}")
    print(f"Provider             : {arch_result.metadata.provider}")
    print(f"Model                : {arch_result.metadata.model}")
    print(f"Latency (ms)         : {arch_result.metadata.latency_ms}")
    print(f"Finish Reason        : {arch_result.metadata.finish_reason}")
    print(
        f"Token Usage          : prompt={arch_result.usage.prompt_tokens}, "
        f"completion={arch_result.usage.completion_tokens}, "
        f"total={arch_result.usage.total_tokens}"
    )

    assert arch_result.success is True, f"ArchitectAgent failed: {arch_result.error}"
    assert arch_result.agent_name == AgentName.ARCHITECT
    assert arch_result.metadata.provider == "ollama"
    assert arch_result.metadata.model is not None
    assert "qwen2.5-coder:7b" in arch_result.metadata.model

    # Step 5: Validate ArchitectureOutput against Pydantic schema
    arch = ArchitectureOutput.model_validate(arch_result.output)
    print("Structured Output    : VALID (ArchitectureOutput)")
    print(f"Components           : {len(arch.components)}")
    print(f"Modules              : {len(arch.modules)}")
    print(f"Tech Decisions       : {len(arch.technology_decisions)}")

    # Step 6: Check consistency between ArchitectureOutput and PlannerOutput tasks
    planned_task_ids = {t.task_id for t in plan.tasks}
    valid_component_ids = {c.component_id for c in arch.components}

    for tid, comp_ids in arch.task_mappings.items():
        assert tid in planned_task_ids, f"Unknown task_id '{tid}' in task_mappings"
        for cid in comp_ids:
            assert cid in valid_component_ids, f"Unknown component_id '{cid}' in task_mappings"

    mapped_from_modules: set[str] = set()
    for mod in arch.modules:
        assert mod.component_id in valid_component_ids
        for tid in mod.mapped_task_ids:
            assert tid in planned_task_ids, f"Unknown task_id '{tid}' in module '{mod.module_name}'"
            mapped_from_modules.add(tid)

    covered_task_ids = set(arch.task_mappings.keys()) | mapped_from_modules
    assert planned_task_ids <= covered_task_ids, (
        f"Unmapped planned tasks: {sorted(planned_task_ids - covered_task_ids)}"
    )
    print(f"Task Consistency     : VALID ({len(planned_task_ids)}/{len(planned_task_ids)} tasks mapped)")
    print("----------------------------------------------------")
