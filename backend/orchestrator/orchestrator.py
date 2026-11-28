"""DEEPSLATE MVP Orchestrator.

Coordinates ``PlannerAgent -> ArchitectAgent -> DeveloperAgent -> TesterAgent``
over a shared ``AgentContext`` and connects Developer and Tester to Amrit's
canonical ``ToolRegistry``.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

from pydantic import ValidationError

from backend.agents.architect import ArchitectAgent
from backend.agents.base import BaseAgent
from backend.agents.context import AgentContext, AgentResult
from backend.agents.developer import DeveloperAgent
from backend.agents.planner import PlannerAgent
from backend.agents.schemas import (
    ArchitectureOutput,
    DeveloperOutput,
    PlannerOutput,
    TestingOutput,
)
from backend.agents.tester import TesterAgent
from backend.llm.gateway import LLMGateway
from backend.llm.schemas import UsageInfo
from backend.orchestrator.schemas import (
    OrchestrationConfig,
    OrchestrationEvent,
    OrchestrationEventType,
    OrchestrationResult,
)
from backend.schemas.common import AgentName, TaskStatus, ToolName, ToolStatus
from backend.tools.registry import (
    ToolRegistry,
    ToolRequest,
    ToolResponse,
    ToolTaskContext,
)

ProgressCallback = Callable[[OrchestrationEvent], Any]
CancellationCheck = Callable[[], Any]


class Orchestrator:
    """MVP orchestrator executing Planner -> Architect -> Developer -> Tester."""

    def __init__(
        self,
        gateway: LLMGateway,
        *,
        tool_registry: ToolRegistry | None = None,
        config: OrchestrationConfig | None = None,
    ) -> None:
        self._gateway = gateway
        self._tool_registry = tool_registry
        self._config = config or OrchestrationConfig()

        agent_kwargs = {
            "gateway": gateway,
            "default_temperature": self._config.default_temperature,
            "default_max_tokens": self._config.default_max_tokens,
            "default_timeout": self._config.default_timeout,
        }
        self._planner = PlannerAgent(**agent_kwargs)
        self._architect = ArchitectAgent(**agent_kwargs)
        self._developer = DeveloperAgent(**agent_kwargs)
        self._tester = TesterAgent(**agent_kwargs)

    # ------------------------------------------------------------------
    # Public entrypoint
    # ------------------------------------------------------------------

    async def run_task(
        self,
        *,
        user_requirement: str,
        project_id: UUID,
        task_id: UUID,
        workspace_id: str,
        constraints: dict[str, Any] | None = None,
        progress_callback: ProgressCallback | None = None,
        cancellation_check: CancellationCheck | None = None,
    ) -> OrchestrationResult:
        """Execute the full MVP pipeline for a single user requirement."""
        context = AgentContext(
            task_id=task_id,
            project_id=project_id,
            workspace_id=workspace_id,
            agent_run_id=uuid4(),
            user_requirement=user_requirement,
            current_state=TaskStatus.PLANNING,
            constraints=dict(constraints or {}),
        )
        agent_results: list[AgentResult] = []
        tool_responses: list[ToolResponse] = []
        developer_outputs: dict[str, dict[str, Any]] = {}
        testing_outputs: dict[str, dict[str, Any]] = {}
        errors: list[str] = []

        await self._emit_event(
            progress_callback,
            event_type="pipeline.started",
            task_id=task_id,
            status=TaskStatus.PLANNING,
            message="Orchestration pipeline started",
        )

        # 1. Planner
        if await self._is_cancelled(cancellation_check):
            return await self._cancelled_result(
                context=context,
                agent_results=agent_results,
                tool_responses=tool_responses,
                developer_outputs=developer_outputs,
                testing_outputs=testing_outputs,
                progress_callback=progress_callback,
            )

        planner_res = await self._run_agent(
            agent=self._planner,
            context=context,
            state=TaskStatus.PLANNING,
            agent_results=agent_results,
            progress_callback=progress_callback,
        )
        if not planner_res.success:
            errors.append(planner_res.error or "PlannerAgent failed")
            return await self._failed_result(
                context=context,
                agent_results=agent_results,
                tool_responses=tool_responses,
                developer_outputs=developer_outputs,
                testing_outputs=testing_outputs,
                errors=errors,
                progress_callback=progress_callback,
            )

        try:
            plan = PlannerOutput.model_validate(planner_res.output)
        except ValidationError as exc:
            errors.append(f"Invalid PlannerOutput: {exc}")
            return await self._failed_result(
                context=context,
                agent_results=agent_results,
                tool_responses=tool_responses,
                developer_outputs=developer_outputs,
                testing_outputs=testing_outputs,
                errors=errors,
                progress_callback=progress_callback,
            )

        context.implementation_plan = planner_res.output
        context.previous_agent_outputs["planner"] = planner_res.output

        # 2. Architect
        if await self._is_cancelled(cancellation_check):
            return await self._cancelled_result(
                context=context,
                agent_results=agent_results,
                tool_responses=tool_responses,
                developer_outputs=developer_outputs,
                testing_outputs=testing_outputs,
                progress_callback=progress_callback,
            )

        arch_res = await self._run_agent(
            agent=self._architect,
            context=context,
            state=TaskStatus.ARCHITECTING,
            agent_results=agent_results,
            progress_callback=progress_callback,
        )
        if not arch_res.success:
            errors.append(arch_res.error or "ArchitectAgent failed")
            return await self._failed_result(
                context=context,
                agent_results=agent_results,
                tool_responses=tool_responses,
                developer_outputs=developer_outputs,
                testing_outputs=testing_outputs,
                errors=errors,
                progress_callback=progress_callback,
            )

        try:
            ArchitectureOutput.model_validate(arch_res.output)
        except ValidationError as exc:
            errors.append(f"Invalid ArchitectureOutput: {exc}")
            return await self._failed_result(
                context=context,
                agent_results=agent_results,
                tool_responses=tool_responses,
                developer_outputs=developer_outputs,
                testing_outputs=testing_outputs,
                errors=errors,
                progress_callback=progress_callback,
            )

        context.architecture = arch_res.output
        context.previous_agent_outputs["architect"] = arch_res.output

        # 3. Developer -> Tester per ordered PlannedTask
        for planned_task in plan.ordered_tasks():
            if await self._is_cancelled(cancellation_check):
                return await self._cancelled_result(
                    context=context,
                    agent_results=agent_results,
                    tool_responses=tool_responses,
                    developer_outputs=developer_outputs,
                    testing_outputs=testing_outputs,
                    progress_callback=progress_callback,
                )

            context.constraints["current_task_id"] = planned_task.task_id

            # 3a. DeveloperAgent
            dev_res = await self._run_agent(
                agent=self._developer,
                context=context,
                state=TaskStatus.DEVELOPING,
                planned_task_id=planned_task.task_id,
                agent_results=agent_results,
                progress_callback=progress_callback,
            )
            if not dev_res.success:
                errors.append(
                    f"DeveloperAgent failed for {planned_task.task_id}: {dev_res.error}"
                )
                return await self._failed_result(
                    context=context,
                    agent_results=agent_results,
                    tool_responses=tool_responses,
                    developer_outputs=developer_outputs,
                    testing_outputs=testing_outputs,
                    errors=errors,
                    progress_callback=progress_callback,
                )

            try:
                dev_out = DeveloperOutput.model_validate(dev_res.output)
            except ValidationError as exc:
                errors.append(f"Invalid DeveloperOutput for {planned_task.task_id}: {exc}")
                return await self._failed_result(
                    context=context,
                    agent_results=agent_results,
                    tool_responses=tool_responses,
                    developer_outputs=developer_outputs,
                    testing_outputs=testing_outputs,
                    errors=errors,
                    progress_callback=progress_callback,
                )

            developer_outputs[planned_task.task_id] = dev_res.output
            context.previous_agent_outputs[f"developer_{planned_task.task_id}"] = dev_res.output

            # 3b. Materialize Developer files via canonical ToolRegistry
            if (
                self._tool_registry is not None
                and self._tool_registry.filesystem_manager is not None
            ):
                if await self._is_cancelled(cancellation_check):
                    return await self._cancelled_result(
                        context=context,
                        agent_results=agent_results,
                        tool_responses=tool_responses,
                        developer_outputs=developer_outputs,
                        testing_outputs=testing_outputs,
                        progress_callback=progress_callback,
                    )

                tool_err = await self._materialize_developer_files(
                    dev_out=dev_out,
                    context=context,
                    planned_task_id=planned_task.task_id,
                    tool_responses=tool_responses,
                    progress_callback=progress_callback,
                )
                if tool_err is not None:
                    errors.append(tool_err)
                    return await self._failed_result(
                        context=context,
                        agent_results=agent_results,
                        tool_responses=tool_responses,
                        developer_outputs=developer_outputs,
                        testing_outputs=testing_outputs,
                        errors=errors,
                        progress_callback=progress_callback,
                    )

            # 3c. TesterAgent
            if await self._is_cancelled(cancellation_check):
                return await self._cancelled_result(
                    context=context,
                    agent_results=agent_results,
                    tool_responses=tool_responses,
                    developer_outputs=developer_outputs,
                    testing_outputs=testing_outputs,
                    progress_callback=progress_callback,
                )

            test_res = await self._run_agent(
                agent=self._tester,
                context=context,
                state=TaskStatus.TESTING,
                planned_task_id=planned_task.task_id,
                agent_results=agent_results,
                progress_callback=progress_callback,
            )
            if not test_res.success:
                errors.append(
                    f"TesterAgent failed for {planned_task.task_id}: {test_res.error}"
                )
                return await self._failed_result(
                    context=context,
                    agent_results=agent_results,
                    tool_responses=tool_responses,
                    developer_outputs=developer_outputs,
                    testing_outputs=testing_outputs,
                    errors=errors,
                    progress_callback=progress_callback,
                )

            try:
                test_out = TestingOutput.model_validate(test_res.output)
            except ValidationError as exc:
                errors.append(f"Invalid TestingOutput for {planned_task.task_id}: {exc}")
                return await self._failed_result(
                    context=context,
                    agent_results=agent_results,
                    tool_responses=tool_responses,
                    developer_outputs=developer_outputs,
                    testing_outputs=testing_outputs,
                    errors=errors,
                    progress_callback=progress_callback,
                )

            testing_outputs[planned_task.task_id] = test_res.output
            context.previous_agent_outputs[f"tester_{planned_task.task_id}"] = test_res.output

            # 3d. Run workspace tests via canonical ToolRegistry when TestingManager is configured
            if (
                self._tool_registry is not None
                and self._tool_registry.testing_manager is not None
            ):
                if await self._is_cancelled(cancellation_check):
                    return await self._cancelled_result(
                        context=context,
                        agent_results=agent_results,
                        tool_responses=tool_responses,
                        developer_outputs=developer_outputs,
                        testing_outputs=testing_outputs,
                        progress_callback=progress_callback,
                    )

                run_tests_err = await self._run_tester_tool(
                    context=context,
                    planned_task_id=planned_task.task_id,
                    tool_responses=tool_responses,
                    progress_callback=progress_callback,
                )
                if run_tests_err is not None:
                    errors.append(run_tests_err)
                    return await self._failed_result(
                        context=context,
                        agent_results=agent_results,
                        tool_responses=tool_responses,
                        developer_outputs=developer_outputs,
                        testing_outputs=testing_outputs,
                        errors=errors,
                        progress_callback=progress_callback,
                    )

            if test_out.overall_assessment == "fail":
                errors.append(
                    f"TesterAgent reported failure for {planned_task.task_id}: "
                    f"{test_out.testing_summary}"
                )
                return await self._failed_result(
                    context=context,
                    agent_results=agent_results,
                    tool_responses=tool_responses,
                    developer_outputs=developer_outputs,
                    testing_outputs=testing_outputs,
                    errors=errors,
                    progress_callback=progress_callback,
                )

        context.current_state = TaskStatus.COMPLETED
        await self._emit_event(
            progress_callback,
            event_type="pipeline.completed",
            task_id=task_id,
            status=TaskStatus.COMPLETED,
            message="Orchestration pipeline completed successfully",
        )
        return self._build_result(
            success=True,
            final_status=TaskStatus.COMPLETED,
            context=context,
            agent_results=agent_results,
            tool_responses=tool_responses,
            developer_outputs=developer_outputs,
            testing_outputs=testing_outputs,
            errors=errors,
        )

    # ------------------------------------------------------------------
    # Internal execution helpers
    # ------------------------------------------------------------------

    async def _run_agent(
        self,
        *,
        agent: BaseAgent,
        context: AgentContext,
        state: TaskStatus,
        agent_results: list[AgentResult],
        planned_task_id: str | None = None,
        progress_callback: ProgressCallback | None = None,
    ) -> AgentResult:
        context.current_state = state
        context.agent_run_id = uuid4()
        context.available_tools = ToolRegistry.list_tools_for_agent(agent.name)

        await self._emit_event(
            progress_callback,
            event_type="agent.started",
            task_id=context.task_id,
            planned_task_id=planned_task_id,
            agent_name=agent.name,
            status=state,
            message=f"Starting {agent.name.value}",
        )

        result = await agent.execute(context)
        agent_results.append(result)
        context.execution_history.append(
            {
                "type": "agent",
                "agent_name": agent.name.value,
                "agent_run_id": str(context.agent_run_id),
                "planned_task_id": planned_task_id,
                "success": result.success,
                "error": result.error,
                "latency_ms": result.metadata.latency_ms,
                "provider": result.metadata.provider,
                "model": result.metadata.model,
            }
        )

        event_type: OrchestrationEventType = (
            "agent.completed" if result.success else "agent.failed"
        )
        await self._emit_event(
            progress_callback,
            event_type=event_type,
            task_id=context.task_id,
            planned_task_id=planned_task_id,
            agent_name=agent.name,
            status=state,
            message=(
                f"Completed {agent.name.value}"
                if result.success
                else f"Failed {agent.name.value}: {result.error}"
            ),
        )
        return result

    async def _materialize_developer_files(
        self,
        *,
        dev_out: DeveloperOutput,
        context: AgentContext,
        planned_task_id: str,
        tool_responses: list[ToolResponse],
        progress_callback: ProgressCallback | None = None,
    ) -> str | None:
        assert self._tool_registry is not None
        tool_ctx = self._build_tool_context(context)

        for gf in dev_out.generated_files:
            req = ToolRequest(
                task_id=context.task_id,
                agent_run_id=context.agent_run_id,
                tool_name=ToolName.CREATE_FILE,
                arguments={
                    "path": gf.path,
                    "content": gf.content,
                    "overwrite": True,
                },
                reason=f"Write generated file '{gf.path}' for {planned_task_id}",
            )
            resp = await self._tool_registry.invoke(
                req,
                agent_name=AgentName.DEVELOPER,
                context=tool_ctx,
            )
            tool_responses.append(resp)
            context.execution_history.append(
                {
                    "type": "tool",
                    "agent_name": AgentName.DEVELOPER.value,
                    "planned_task_id": planned_task_id,
                    "tool_name": ToolName.CREATE_FILE.value,
                    "path": gf.path,
                    "status": resp.status.value,
                    "duration_ms": resp.duration_ms,
                }
            )
            if resp.status != ToolStatus.SUCCESS:
                msg = resp.error.message if resp.error else "Tool execution failed"
                await self._emit_event(
                    progress_callback,
                    event_type="tool.failed",
                    task_id=context.task_id,
                    planned_task_id=planned_task_id,
                    agent_name=AgentName.DEVELOPER,
                    status=context.current_state,
                    message=f"create_file failed for '{gf.path}': {msg}",
                )
                return f"Tool create_file failed for '{gf.path}': {msg}"

            await self._emit_event(
                progress_callback,
                event_type="tool.completed",
                task_id=context.task_id,
                planned_task_id=planned_task_id,
                agent_name=AgentName.DEVELOPER,
                status=context.current_state,
                message=f"Wrote '{gf.path}' via ToolRegistry",
            )
        return None

    async def _run_tester_tool(
        self,
        *,
        context: AgentContext,
        planned_task_id: str,
        tool_responses: list[ToolResponse],
        progress_callback: ProgressCallback | None = None,
    ) -> str | None:
        assert self._tool_registry is not None
        tool_ctx = self._build_tool_context(context)
        req = ToolRequest(
            task_id=context.task_id,
            agent_run_id=context.agent_run_id,
            tool_name=ToolName.RUN_TESTS,
            arguments={"framework": "auto"},
            reason=f"Run automated tests for {planned_task_id}",
        )
        resp = await self._tool_registry.invoke(
            req,
            agent_name=AgentName.TESTER,
            context=tool_ctx,
        )
        tool_responses.append(resp)
        context.execution_history.append(
            {
                "type": "tool",
                "agent_name": AgentName.TESTER.value,
                "planned_task_id": planned_task_id,
                "tool_name": ToolName.RUN_TESTS.value,
                "status": resp.status.value,
                "duration_ms": resp.duration_ms,
            }
        )
        if resp.status != ToolStatus.SUCCESS:
            msg = resp.error.message if resp.error else "run_tests failed"
            await self._emit_event(
                progress_callback,
                event_type="tool.failed",
                task_id=context.task_id,
                planned_task_id=planned_task_id,
                agent_name=AgentName.TESTER,
                status=context.current_state,
                message=f"run_tests failed for {planned_task_id}: {msg}",
            )
            return f"Tool run_tests failed for {planned_task_id}: {msg}"

        await self._emit_event(
            progress_callback,
            event_type="tool.completed",
            task_id=context.task_id,
            planned_task_id=planned_task_id,
            agent_name=AgentName.TESTER,
            status=context.current_state,
            message=f"Ran tests for {planned_task_id} via ToolRegistry",
        )
        return None

    def _build_tool_context(self, context: AgentContext) -> ToolTaskContext:
        return ToolTaskContext(
            task_id=context.task_id,
            project_id=context.project_id,
            workspace_id=context.workspace_id,
            agent_run_id=context.agent_run_id,
            default_timeout_seconds=self._config.tool_timeout_seconds,
        )

    async def _is_cancelled(self, cancellation_check: CancellationCheck | None) -> bool:
        if cancellation_check is None:
            return False
        res = cancellation_check()
        if inspect.isawaitable(res):
            res = await res
        return bool(res)

    async def _emit_event(
        self,
        callback: ProgressCallback | None,
        *,
        event_type: OrchestrationEventType,
        task_id: UUID,
        status: TaskStatus,
        message: str,
        planned_task_id: str | None = None,
        agent_name: AgentName | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        if callback is None:
            return
        event = OrchestrationEvent(
            event_type=event_type,
            task_id=task_id,
            planned_task_id=planned_task_id,
            agent_name=agent_name,
            status=status,
            message=message,
            details=details or {},
        )
        res = callback(event)
        if inspect.isawaitable(res):
            await res

    async def _failed_result(
        self,
        *,
        context: AgentContext,
        agent_results: list[AgentResult],
        tool_responses: list[ToolResponse],
        developer_outputs: dict[str, dict[str, Any]],
        testing_outputs: dict[str, dict[str, Any]],
        errors: list[str],
        progress_callback: ProgressCallback | None,
    ) -> OrchestrationResult:
        context.current_state = TaskStatus.FAILED
        await self._emit_event(
            progress_callback,
            event_type="pipeline.failed",
            task_id=context.task_id,
            status=TaskStatus.FAILED,
            message=errors[-1] if errors else "Orchestration pipeline failed",
        )
        return self._build_result(
            success=False,
            final_status=TaskStatus.FAILED,
            context=context,
            agent_results=agent_results,
            tool_responses=tool_responses,
            developer_outputs=developer_outputs,
            testing_outputs=testing_outputs,
            errors=errors,
        )

    async def _cancelled_result(
        self,
        *,
        context: AgentContext,
        agent_results: list[AgentResult],
        tool_responses: list[ToolResponse],
        developer_outputs: dict[str, dict[str, Any]],
        testing_outputs: dict[str, dict[str, Any]],
        progress_callback: ProgressCallback | None,
    ) -> OrchestrationResult:
        context.current_state = TaskStatus.CANCELLED
        await self._emit_event(
            progress_callback,
            event_type="pipeline.cancelled",
            task_id=context.task_id,
            status=TaskStatus.CANCELLED,
            message="Orchestration pipeline cancelled",
        )
        return self._build_result(
            success=False,
            final_status=TaskStatus.CANCELLED,
            context=context,
            agent_results=agent_results,
            tool_responses=tool_responses,
            developer_outputs=developer_outputs,
            testing_outputs=testing_outputs,
            errors=["Pipeline cancelled"],
        )

    def _build_result(
        self,
        *,
        success: bool,
        final_status: TaskStatus,
        context: AgentContext,
        agent_results: list[AgentResult],
        tool_responses: list[ToolResponse],
        developer_outputs: dict[str, dict[str, Any]],
        testing_outputs: dict[str, dict[str, Any]],
        errors: list[str],
    ) -> OrchestrationResult:
        total_usage = UsageInfo(
            prompt_tokens=sum(r.usage.prompt_tokens for r in agent_results),
            completion_tokens=sum(r.usage.completion_tokens for r in agent_results),
            total_tokens=sum(r.usage.total_tokens for r in agent_results),
        )
        total_latency_ms = sum(r.metadata.latency_ms for r in agent_results)
        return OrchestrationResult(
            success=success,
            final_status=final_status,
            task_id=context.task_id,
            project_id=context.project_id,
            workspace_id=context.workspace_id,
            agent_results=agent_results,
            tool_responses=tool_responses,
            planner_output=context.implementation_plan,
            architecture_output=context.architecture,
            developer_outputs=developer_outputs,
            testing_outputs=testing_outputs,
            execution_history=list(context.execution_history),
            errors=errors,
            total_usage=total_usage,
            total_latency_ms=total_latency_ms,
            context=context,
        )
