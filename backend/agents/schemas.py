"""Structured Pydantic output schemas for DEEPSLATE agents."""

from __future__ import annotations

import posixpath
from collections import deque
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


def _validate_safe_relative_path(path: str, field_label: str = "path") -> str:
    """Reject empty, absolute, or traversal paths.  Normalise separators to forward slashes."""
    if not path or not path.strip():
        raise ValueError(f"{field_label} must not be empty")
    normalised = path.strip().replace("\\", "/")
    if posixpath.isabs(normalised):
        raise ValueError(f"{field_label} must be a relative path, got '{path}'")
    # Resolve without a filesystem root to detect traversal.
    resolved = posixpath.normpath(normalised)
    if resolved.startswith(".."):
        raise ValueError(f"{field_label} must not traverse parent directories, got '{path}'")
    return normalised


# ---------------------------------------------------------------------------
# Planner Agent schemas
# ---------------------------------------------------------------------------


class RequirementsSummary(BaseModel):
    """Functional and technical requirements extracted from the user prompt."""

    functional: list[str] = Field(default_factory=list)
    technical: list[str] = Field(default_factory=list)


class PlannedTask(BaseModel):
    """Single ordered development task produced by the Planner Agent."""

    task_id: str = Field(min_length=1, max_length=64)
    task_title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1)
    dependencies: list[str] = Field(default_factory=list)
    expected_files: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(min_length=1)
    priority: Literal["critical", "high", "medium", "low"] = "medium"
    estimated_complexity: Literal["low", "medium", "high"] = "medium"


class PlannerOutput(BaseModel):
    """Validated development plan returned by ``PlannerAgent``."""

    project_summary: str = Field(min_length=1)
    requirements: RequirementsSummary
    architecture_overview: str = Field(min_length=1)
    tasks: list[PlannedTask] = Field(min_length=1)
    risks: list[str] = Field(default_factory=list)
    unresolved_questions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_task_dependencies(self) -> "PlannerOutput":
        """Ensure task IDs are unique and dependencies form a valid DAG."""
        task_ids = [t.task_id for t in self.tasks]
        if len(task_ids) != len(set(task_ids)):
            raise ValueError("Duplicate task_id found in planned tasks")

        valid_ids = set(task_ids)
        adj: dict[str, list[str]] = {tid: [] for tid in task_ids}
        in_degree: dict[str, int] = {tid: 0 for tid in task_ids}

        for task in self.tasks:
            for dep in task.dependencies:
                if dep == task.task_id:
                    raise ValueError(f"Task '{task.task_id}' cannot depend on itself")
                if dep not in valid_ids:
                    raise ValueError(
                        f"Task '{task.task_id}' depends on unknown task_id '{dep}'"
                    )
                adj[dep].append(task.task_id)
                in_degree[task.task_id] += 1

        # Kahn's algorithm to detect cycles.
        queue = deque(tid for tid, deg in in_degree.items() if deg == 0)
        visited = 0
        while queue:
            current = queue.popleft()
            visited += 1
            for nxt in adj[current]:
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)

        if visited != len(task_ids):
            raise ValueError("Circular dependency detected among planned tasks")

        return self

    def ordered_tasks(self) -> list[PlannedTask]:
        """Return tasks in topological dependency order (preserving original order on ties)."""
        by_id = {t.task_id: t for t in self.tasks}
        adj: dict[str, list[str]] = {t.task_id: [] for t in self.tasks}
        in_degree: dict[str, int] = {t.task_id: 0 for t in self.tasks}

        for task in self.tasks:
            for dep in task.dependencies:
                adj[dep].append(task.task_id)
                in_degree[task.task_id] += 1

        queue = deque(t.task_id for t in self.tasks if in_degree[t.task_id] == 0)
        ordered: list[PlannedTask] = []
        while queue:
            tid = queue.popleft()
            ordered.append(by_id[tid])
            for nxt in adj[tid]:
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)

        return ordered


# ---------------------------------------------------------------------------
# Architect Agent schemas
# ---------------------------------------------------------------------------


class ArchitectureOverview(BaseModel):
    """High-level architectural summary distinguishing confirmed vs recommended items."""

    summary: str = Field(min_length=1)
    architectural_style: str = Field(min_length=1)
    confirmed_requirements: list[str] = Field(default_factory=list)
    architectural_recommendations: list[str] = Field(default_factory=list)
    security_considerations: list[str] = Field(default_factory=list)
    scalability_considerations: list[str] = Field(default_factory=list)


class ComponentDefinition(BaseModel):
    """Logical system component across frontend, backend, database, or infrastructure."""

    component_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    layer: Literal["frontend", "backend", "database", "infrastructure"]
    responsibility: str = Field(min_length=1)
    dependencies: list[str] = Field(default_factory=list)


class ModuleDefinition(BaseModel):
    """Concrete application module mapped to a component and planned tasks."""

    module_name: str = Field(min_length=1, max_length=120)
    component_id: str = Field(min_length=1, max_length=64)
    responsibility: str = Field(min_length=1)
    files: list[str] = Field(default_factory=list)
    mapped_task_ids: list[str] = Field(default_factory=list)


class InterfaceDefinition(BaseModel):
    """API or internal module interface contract."""

    interface_name: str = Field(min_length=1, max_length=120)
    interface_type: Literal["rest", "websocket", "internal_python", "cli", "database"]
    producer: str = Field(min_length=1)
    consumer: str = Field(min_length=1)
    endpoint_or_signature: str = Field(min_length=1)
    request_schema: str = Field(default="")
    response_schema: str = Field(default="")
    description: str = Field(min_length=1)


class DataFlowDefinition(BaseModel):
    """End-to-end data flow between components."""

    flow_name: str = Field(min_length=1, max_length=120)
    source: str = Field(min_length=1)
    destination: str = Field(min_length=1)
    protocol_or_mechanism: str = Field(min_length=1)
    steps: list[str] = Field(min_length=1)


class TechnologyDecision(BaseModel):
    """Technology and dependency choice with explicit requirement vs recommendation flag."""

    category: str = Field(min_length=1, max_length=64)
    choice: str = Field(min_length=1, max_length=120)
    rationale: str = Field(min_length=1)
    is_confirmed_requirement: bool = False
    dependencies: list[str] = Field(default_factory=list)


class DirectoryStructure(BaseModel):
    """Proposed project directory layout."""

    root_name: str = Field(min_length=1, max_length=120)
    directories: list[str] = Field(min_length=1)
    key_files: list[str] = Field(min_length=1)
    tree_summary: str = Field(min_length=1)


class ArchitectureRisk(BaseModel):
    """Architectural risk or unresolved decision."""

    risk_id: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1)
    severity: Literal["high", "medium", "low"] = "medium"
    mitigation: str = Field(min_length=1)
    is_unresolved_decision: bool = False


class ArchitectureOutput(BaseModel):
    """Validated technical architecture produced by ``ArchitectAgent``."""

    overview: ArchitectureOverview
    components: list[ComponentDefinition] = Field(min_length=1)
    modules: list[ModuleDefinition] = Field(min_length=1)
    interfaces: list[InterfaceDefinition] = Field(default_factory=list)
    data_flows: list[DataFlowDefinition] = Field(default_factory=list)
    technology_decisions: list[TechnologyDecision] = Field(min_length=1)
    directory_structure: DirectoryStructure
    task_mappings: dict[str, list[str]] = Field(default_factory=dict)
    risks: list[ArchitectureRisk] = Field(default_factory=list)
    unresolved_decisions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_architecture_integrity(self) -> "ArchitectureOutput":
        """Validate component DAG, module component references, and task_mappings."""
        comp_ids = [c.component_id for c in self.components]
        if len(comp_ids) != len(set(comp_ids)):
            raise ValueError("Duplicate component_id found in components")

        valid_comps = set(comp_ids)
        adj: dict[str, list[str]] = {cid: [] for cid in comp_ids}
        in_degree: dict[str, int] = {cid: 0 for cid in comp_ids}

        for comp in self.components:
            for dep in comp.dependencies:
                if dep == comp.component_id:
                    raise ValueError(
                        f"Component '{comp.component_id}' cannot depend on itself"
                    )
                if dep not in valid_comps:
                    raise ValueError(
                        f"Component '{comp.component_id}' depends on unknown component_id '{dep}'"
                    )
                adj[dep].append(comp.component_id)
                in_degree[comp.component_id] += 1

        queue = deque(cid for cid, deg in in_degree.items() if deg == 0)
        visited = 0
        while queue:
            current = queue.popleft()
            visited += 1
            for nxt in adj[current]:
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)

        if visited != len(comp_ids):
            raise ValueError("Circular dependency detected among architectural components")

        for mod in self.modules:
            if mod.component_id not in valid_comps:
                raise ValueError(
                    f"Module '{mod.module_name}' references unknown component_id '{mod.component_id}'"
                )

        for task_id, mapped_comps in self.task_mappings.items():
            for cid in mapped_comps:
                if cid not in valid_comps:
                    raise ValueError(
                        f"task_mappings['{task_id}'] references unknown component_id '{cid}'"
                    )

        return self


# ---------------------------------------------------------------------------
# Developer Agent schemas
# ---------------------------------------------------------------------------


class GeneratedFile(BaseModel):
    """A single source file proposed by the DeveloperAgent.

    File contents are returned as a structured artifact.  Actual disk writes
    are performed by Amrit's Tool Registry — never directly by this agent.
    """

    path: str = Field(min_length=1)
    content: str = Field(min_length=1)
    language: str = Field(min_length=1, max_length=64)
    purpose: str = Field(min_length=1)

    @field_validator("path")
    @classmethod
    def validate_path(cls, v: str) -> str:
        return _validate_safe_relative_path(v, field_label="GeneratedFile.path")


class ImplementationChange(BaseModel):
    """Describes a change to an existing file (modify, delete, rename)."""

    file_path: str = Field(min_length=1)
    change_type: Literal["create", "modify", "delete", "rename"]
    explanation: str = Field(min_length=1)

    @field_validator("file_path")
    @classmethod
    def validate_file_path(cls, v: str) -> str:
        return _validate_safe_relative_path(v, field_label="ImplementationChange.file_path")


class DeveloperOutput(BaseModel):
    """Validated implementation artifacts returned by ``DeveloperAgent``."""

    task_id: str = Field(min_length=1, max_length=64)
    implementation_summary: str = Field(min_length=1)
    generated_files: list[GeneratedFile] = Field(min_length=1)
    changes: list[ImplementationChange] = Field(default_factory=list)
    dependencies_required: list[str] = Field(default_factory=list)
    unresolved_issues: list[str] = Field(default_factory=list)
    implementation_notes: str = Field(default="")

    @model_validator(mode="after")
    def validate_no_duplicate_paths(self) -> "DeveloperOutput":
        """Reject duplicate file paths across generated_files."""
        seen: set[str] = set()
        for gf in self.generated_files:
            if gf.path in seen:
                raise ValueError(
                    f"Duplicate generated file path '{gf.path}' in DeveloperOutput"
                )
            seen.add(gf.path)
        return self


# ---------------------------------------------------------------------------
# Tester Agent schemas
# ---------------------------------------------------------------------------


class TestCase(BaseModel):
    """A single proposed test case targeting one acceptance criterion or behaviour."""

    test_name: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1)
    acceptance_criterion: str = Field(min_length=1)
    test_type: Literal["unit", "integration", "contract", "regression", "security"] = "unit"
    expected_result: str = Field(min_length=1)
    test_steps: list[str] = Field(min_length=1)
    required_fixtures: list[str] = Field(default_factory=list)


class TestResult(BaseModel):
    """Analysis result for a single test case (no actual execution — LLM analysis only)."""

    test_name: str = Field(min_length=1, max_length=200)
    status: Literal["proposed", "verified", "suspected_failure", "missing_coverage", "blocked"]
    severity: Literal["critical", "high", "medium", "low", "info"] = "medium"
    finding: str = Field(min_length=1)
    evidence: str = Field(default="")
    is_verified: bool = False
    recommendation: str = Field(default="")


class TestingOutput(BaseModel):
    """Structured testing report returned by ``TesterAgent``."""

    task_id: str = Field(min_length=1, max_length=64)
    testing_summary: str = Field(min_length=1)
    acceptance_criteria_coverage: dict[str, bool] = Field(default_factory=dict)
    test_cases: list[TestCase] = Field(min_length=1)
    results: list[TestResult] = Field(default_factory=list)
    missing_coverage: list[str] = Field(default_factory=list)
    suspected_defects: list[str] = Field(default_factory=list)
    potential_regressions: list[str] = Field(default_factory=list)
    overall_assessment: Literal["pass", "fail", "needs_review"] = "needs_review"
    testing_notes: str = Field(default="")

    @model_validator(mode="after")
    def validate_test_name_uniqueness(self) -> "TestingOutput":
        """Reject duplicate test_name values across test_cases."""
        seen: set[str] = set()
        for tc in self.test_cases:
            if tc.test_name in seen:
                raise ValueError(
                    f"Duplicate test_name '{tc.test_name}' in TestingOutput.test_cases"
                )
            seen.add(tc.test_name)
        return self


# ---------------------------------------------------------------------------
# Debugger Agent schemas
# ---------------------------------------------------------------------------


class DebugIssue(BaseModel):
    """A single diagnosed defect or suspected issue identified by ``DebuggerAgent``."""

    issue_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    severity: Literal["critical", "high", "medium", "low", "info"] = "medium"
    affected_files: list[str] = Field(min_length=1)
    root_cause: str = Field(min_length=1)
    evidence: str = Field(default="")
    is_confirmed: bool = False
    confidence: Literal["high", "medium", "low"] = "medium"
    related_test_names: list[str] = Field(default_factory=list)
    requires_human_intervention: bool = False

    @field_validator("affected_files")
    @classmethod
    def validate_affected_files(cls, files: list[str]) -> list[str]:
        return [
            _validate_safe_relative_path(path, field_label="DebugIssue.affected_files")
            for path in files
        ]


class ProposedFix(BaseModel):
    """A targeted code correction proposed by ``DebuggerAgent`` (never written to disk)."""

    file_path: str = Field(min_length=1)
    change_type: Literal["modify", "create", "delete"] = "modify"
    target_issue_ids: list[str] = Field(default_factory=list)
    explanation: str = Field(min_length=1)
    proposed_content: str = Field(default="")
    language: str = Field(default="python", min_length=1, max_length=64)

    @field_validator("file_path")
    @classmethod
    def validate_file_path(cls, v: str) -> str:
        return _validate_safe_relative_path(v, field_label="ProposedFix.file_path")


class DebuggingOutput(BaseModel):
    """Structured root-cause analysis and fix proposals returned by ``DebuggerAgent``."""

    task_id: str = Field(min_length=1, max_length=64)
    debugging_summary: str = Field(min_length=1)
    issues: list[DebugIssue] = Field(default_factory=list)
    proposed_fixes: list[ProposedFix] = Field(default_factory=list)
    unresolved_issues: list[str] = Field(default_factory=list)
    human_intervention_required: list[str] = Field(default_factory=list)
    debugging_notes: str = Field(default="")

    @model_validator(mode="after")
    def validate_unique_targets_and_ids(self) -> "DebuggingOutput":
        """Reject duplicate fix targets and duplicate issue IDs."""
        seen_paths: set[str] = set()
        for fix in self.proposed_fixes:
            if fix.file_path in seen_paths:
                raise ValueError(
                    f"Duplicate fix target '{fix.file_path}' in DebuggingOutput.proposed_fixes"
                )
            seen_paths.add(fix.file_path)

        seen_ids: set[str] = set()
        for issue in self.issues:
            if issue.issue_id in seen_ids:
                raise ValueError(
                    f"Duplicate issue_id '{issue.issue_id}' in DebuggingOutput.issues"
                )
            seen_ids.add(issue.issue_id)

        return self
