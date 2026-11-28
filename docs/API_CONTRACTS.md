# DEEPSLATE — API & Module Interface Contracts

**Version:** 1.0  
**Date:** 28 November 2026  
**Source of Truth:** [ARCHITECTURE.md](./ARCHITECTURE.md)  
**Status:** Frozen Contract Specification for Parallel MVP Development

---

## 1. Overview & Conventions

This document defines the exact wire protocols, data schemas, database entities, Python module interfaces, and security contracts between DEEPSLATE's four modules:

| # | Module | Owner | Scope |
|---|---|---|---|
| 1 | **AI Agent Engine** | Kartik | `backend/agents/`, `backend/llm/`, `backend/services/` (orchestrator), `backend/tools/` (agent side) |
| 2 | **Backend API & Database** | Aman | `backend/api/`, `backend/database/`, `backend/services/` (worker & events), `backend/main.py`, `backend/config.py`, auth |
| 3 | **React Frontend** | Aditya | `frontend/` (REST client, WebSocket client, UI state) |
| 4 | **Docker Execution Engine** | Amrit | `docker/` (sandbox image, container manager, filesystem, executor, test runner), `backend/tools/` (execution side) |

### 1.1 Binding Wire & Data Conventions

- **Architecture:** Single-server modular monolith (FastAPI + SQLite + in-process `asyncio` worker + Docker). No Redis, Celery, microservices, or message brokers.
- **IDs:** UUID v4 strings (`"550e8400-e29b-41d4-a716-446655440000"`).
- **Timestamps:** ISO 8601 UTC strings ending in `Z` on the wire (e.g., `"2026-11-28T12:00:00Z"`), stored in SQLite as UTC `DateTime`.
- **JSON Field Naming:** `snake_case` across all REST payloads, WebSocket events, Pydantic models, and TypeScript interfaces.
- **REST Base Path:** `/api/v1`
- **WebSocket Path:** `/ws/tasks/{task_id}`
- **Workspace Paths:** Relative POSIX paths rooted at the project workspace (`"src/main.py"`, `"tests/test_main.py"`). Leading `/`, `..`, and host absolute paths are always rejected.

---

## 2. Authentication & Authorization Requirements

Per `ARCHITECTURE.md` Sections 2.3, 6.2, 8.1, and 11, every project and task belongs to a user, and authorization is enforced server-side at every boundary.

### 2.1 User Authentication (User -> Backend)

- **Mandatory from Phase 1:** JWT authentication is enforced on all protected endpoints from initial Phase 1 delivery. No `AUTH_DISABLED` bypass exists.
- **Mechanism:** JWT Bearer Token (`Authorization: Bearer <access_token>`) signed with `JWT_ALGORITHM` (`HS256`) using `JWT_SECRET_KEY` from environment variables.
- **Password Hashing:** `bcrypt` or `argon2` via `passlib` / `pwdlib` (never store plaintext or raw hashes).
- **Token Claims:**
  - `sub`: `user_id` (UUID string)
  - `email`: user email string
  - `exp`: expiration Unix timestamp (configured via `JWT_EXPIRE_MINUTES`, default `1440` = 24 hours)
  - `iat`: issued-at Unix timestamp
- **Public (Unauthenticated) Endpoints:**
  - `GET /api/v1/health`
  - `POST /api/v1/auth/register`
  - `POST /api/v1/auth/login`
- **Protected Endpoints:** Every `/projects*`, `/tasks*`, and `/auth/me` endpoint requires a valid Bearer token. Missing or invalid tokens return HTTP `401` (`UNAUTHORIZED`).

### 2.2 Resource Ownership Authorization

- Every `Project` has `user_id`.
- Every `Task` belongs to a `Project` (`project_id`).
- Before reading, modifying, cancelling, retrying, listing files, or subscribing via WebSocket:
  - If the resource does not exist -> return HTTP `404` (`NOT_FOUND`).
  - If `resource.project.user_id != current_user.id` -> return HTTP `403` (`FORBIDDEN`).

### 2.3 WebSocket Authentication

- Browsers cannot send custom `Authorization` headers in the native `WebSocket` API.
- **Connection Auth:** Pass the JWT in the query string:
  `ws://<host>/ws/tasks/{task_id}?token=<access_token>`
- **Validation on Handshake:**
  1. Validate JWT signature and expiration. If invalid/missing -> close with WebSocket code `4001` (`Unauthorized`).
  2. Verify `task_id` exists. If not -> close with code `4004` (`Task not found`).
  3. Verify `task.project.user_id == current_user.id`. If not -> close with code `4003` (`Forbidden`).

### 2.4 Control Plane -> LLM & Execution Boundaries

- **LLM API Keys:** Loaded exclusively from backend environment variables (`GEMINI_API_KEY`, `GROQ_API_KEY`, `OLLAMA_BASE_URL`). Never exposed to frontend, prompts, logs, or container environments.
- **Agent -> Tool Boundary:** Agents can only call tools registered in `backend/tools/` and permitted for their `agent_name` (see Section 8.2). Tool permissions are enforced server-side in Python, never trusted from LLM output.
- **Execution Worker -> Docker Boundary:** Containers run non-root, unprivileged, without Docker socket access, with only `workspaces/{project_id}` mounted.

---

## 3. Task Lifecycle & Status Definitions

### 3.1 Task Status Enum

| Status | Category | Meaning |
|---|---|---|
| `PENDING` | Transient | Task created prior to immediate enqueue (not exposed as an idle manual-start state). |
| `QUEUED` | Active (Waiting) | Enqueued for the in-process `asyncio` worker. |
| `PLANNING` | Active (Agent) | `Planner` agent is analyzing the requirement. |
| `ARCHITECTING` | Active (Agent) | `Architect` agent is designing architecture and file plan. |
| `DEVELOPING` | Active (Agent) | `Developer` agent is creating/updating source files. |
| `EXECUTING` | Active (Execution) | Commands are running inside the project Docker container. |
| `TESTING` | Active (Agent/Exec) | `Tester` agent is running tests and evaluating results. |
| `DEBUGGING` | Active (Agent) | `Debugger` agent is diagnosing failures and proposing fixes. |
| `REVIEWING` | Active (Agent) | `Reviewer` agent is evaluating completeness (optional MVP step). |
| `AWAITING_APPROVAL` | Paused (Gate) | Paused awaiting explicit user approval decision for a sensitive tool operation. |
| `COMPLETED` | Terminal | Deliverable verified and artifacts persisted. |
| `FAILED` | Terminal (Retryable) | Unrecoverable error, retries exhausted, approval rejected, or interrupted by server restart. |
| `CANCELLED` | Terminal | Cancelled by user request. |

### 3.2 Allowed State Transitions

Only the **Orchestrator** (and **API** for initial `QUEUED` creation, user `CANCELLED`, approval resolution, or `FAILED` -> `QUEUED` retry) may transition task states. Every transition MUST persist the new `tasks.status`, record a `task_events` row (`task.status_changed`), and broadcast it over WebSocket.

| From Status | Allowed To Statuses | Trigger |
|---|---|---|
| `PENDING` | `QUEUED`, `CANCELLED` | Immediate enqueue on creation / user cancel |
| `QUEUED` | `PLANNING`, `FAILED`, `CANCELLED` | Worker picks up task / startup failure / user cancel |
| `PLANNING` | `ARCHITECTING`, `FAILED`, `CANCELLED` | Planner succeeds / retries exhausted / restart / cancel |
| `ARCHITECTING` | `DEVELOPING`, `FAILED`, `CANCELLED` | Architect succeeds / retries exhausted / restart / cancel |
| `DEVELOPING` | `EXECUTING`, `TESTING`, `AWAITING_APPROVAL`, `FAILED`, `CANCELLED` | Code written -> execute or test / sensitive op gate / retries exhausted / restart / cancel |
| `EXECUTING` | `TESTING`, `DEVELOPING`, `DEBUGGING`, `AWAITING_APPROVAL`, `FAILED`, `CANCELLED` | Command succeeds -> test or continue / fails -> debug / sensitive op gate / restart / cancel |
| `TESTING` | `REVIEWING`, `COMPLETED`, `DEBUGGING`, `AWAITING_APPROVAL`, `FAILED`, `CANCELLED` | Tests pass -> review or complete / fail -> debug / sensitive op gate / restart / cancel |
| `DEBUGGING` | `DEVELOPING`, `TESTING`, `AWAITING_APPROVAL`, `FAILED`, `CANCELLED` | Fix applied -> re-develop or re-test / sensitive op gate / max debug cycles / restart / cancel |
| `REVIEWING` | `COMPLETED`, `DEVELOPING`, `FAILED`, `CANCELLED` | Approved -> complete / changes requested -> develop / restart / cancel |
| `AWAITING_APPROVAL` | `DEVELOPING`, `EXECUTING`, `TESTING`, `DEBUGGING`, `FAILED`, `CANCELLED` | User approves (resumes prior active stage) / user rejects or restart -> `FAILED` / user cancel |
| `FAILED` | `QUEUED` | User calls `POST /api/v1/tasks/{task_id}/retry` |
| `COMPLETED` | *(none)* | Terminal state |
| `CANCELLED` | *(none)* | Terminal state |

### 3.3 Retry, Debugging, and Recovery Rules

- **Recoverable Operation Retries:** Maximum **3** attempts (`MAX_OPERATION_RETRIES = 3`) for transient LLM timeouts, invalid structured output, or recoverable tool errors. Increment `tasks.retry_count`.
- **Debugging Cycles:** Maximum **3** full debug cycles (`TESTING -> DEBUGGING -> DEVELOPING -> TESTING`) per task (`MAX_DEBUG_CYCLES = 3`). Exceeding 3 cycles transitions the task to `FAILED` with error code `DEBUG_CYCLES_EXHAUSTED`.
- **Cancellation:** `POST /api/v1/tasks/{task_id}/cancel` sets a cancellation flag (or transitions `QUEUED`/`AWAITING_APPROVAL` immediately to `CANCELLED`). The orchestrator checks cancellation before each agent step and tool call, stops any running container process, and transitions to `CANCELLED`.
- **Checkpoints & Restart Recovery:** After each completed agent stage (and before entering `AWAITING_APPROVAL`), the orchestrator persists a JSON checkpoint in `tasks.checkpoint_data`. On server restart, the FastAPI `lifespan` startup sweep marks any interrupted active task (`PLANNING`..`REVIEWING`, `EXECUTING`, `AWAITING_APPROVAL`) as `FAILED` (`error_code = "SERVER_RESTART_INTERRUPTED"`), emits `task.status_changed` + `task.failed`, and leaves `QUEUED` tasks untouched. Preserved `checkpoint_data` allows the user to explicitly resume or restart via `POST /api/v1/tasks/{task_id}/retry`.

---

## 4. Database Entities & Relationships

Database: **SQLite** with `PRAGMA foreign_keys = ON`. ORM: **SQLAlchemy 2.x**.  
All primary keys are `String(36)` UUIDs. All timestamps are UTC `DateTime`.

### 4.1 Entity Relationship Summary

```
users (1) ──────< (N) projects (1) ──────< (N) tasks
                                                 │
   ┌────────────────┬───────────────┬────────────┼───────┬──────────────┐
   ▼                ▼               ▼            ▼       ▼              ▼
agent_runs (N)  task_events (N)  tool_calls (N)  approvals (N)  artifacts (N)
   │                                ▲            ▲
   ├──────< (N) messages            │            │
   ├──────< (N) tool_calls ─────────┘            │
   └──────< (N) approvals ───────────────────────┘
```

### 4.2 Table Specifications

#### `users`
| Column | SQL Type | Constraints | Description |
|---|---|---|---|
| `id` | `VARCHAR(36)` | PK | UUID |
| `email` | `VARCHAR(255)` | NOT NULL, UNIQUE, INDEX | User login email |
| `password_hash` | `VARCHAR(255)` | NOT NULL | Salted password hash |
| `created_at` | `DATETIME` | NOT NULL | UTC creation time |

#### `projects`
| Column | SQL Type | Constraints | Description |
|---|---|---|---|
| `id` | `VARCHAR(36)` | PK | UUID |
| `user_id` | `VARCHAR(36)` | FK -> `users.id` (CASCADE), NOT NULL, INDEX | Owner user |
| `name` | `VARCHAR(120)` | NOT NULL | Project display name |
| `description` | `TEXT` | NULLABLE | Optional project description |
| `workspace_id` | `VARCHAR(64)` | NOT NULL, UNIQUE | Workspace folder identifier (default: same as `project.id`) |
| `created_at` | `DATETIME` | NOT NULL | UTC creation time |

#### `tasks`
| Column | SQL Type | Constraints | Description |
|---|---|---|---|
| `id` | `VARCHAR(36)` | PK | UUID |
| `project_id` | `VARCHAR(36)` | FK -> `projects.id` (CASCADE), NOT NULL, INDEX | Parent project |
| `status` | `VARCHAR(32)` | NOT NULL, INDEX | One of Section 3.1 statuses |
| `requirement` | `TEXT` | NOT NULL | Natural-language user requirement |
| `model_preference` | `VARCHAR(64)` | NULLABLE | Optional preferred provider/model |
| `retry_count` | `INTEGER` | NOT NULL, DEFAULT `0` | Current operation retry count |
| `debug_cycle_count` | `INTEGER` | NOT NULL, DEFAULT `0` | Current debug loop iteration (`0..3`) |
| `checkpoint_data` | `TEXT` (JSON) | NULLABLE | Serialized orchestrator checkpoint (`architecture`, `plan`, last completed stage) |
| `error_message` | `TEXT` | NULLABLE | Failure summary when `status == FAILED` |
| `created_at` | `DATETIME` | NOT NULL | UTC creation time |
| `updated_at` | `DATETIME` | NOT NULL | UTC last status/update time |

#### `agent_runs`
| Column | SQL Type | Constraints | Description |
|---|---|---|---|
| `id` | `VARCHAR(36)` | PK | UUID |
| `task_id` | `VARCHAR(36)` | FK -> `tasks.id` (CASCADE), NOT NULL, INDEX | Parent task |
| `agent_name` | `VARCHAR(32)` | NOT NULL | `planner`, `architect`, `developer`, `tester`, `debugger`, `reviewer` |
| `status` | `VARCHAR(32)` | NOT NULL, INDEX | `RUNNING`, `COMPLETED`, `FAILED`, `CANCELLED` |
| `model_used` | `VARCHAR(128)` | NULLABLE | Actual LiteLLM model identifier used |
| `input` | `TEXT` (JSON) | NOT NULL | Serialized input context snapshot |
| `output` | `TEXT` (JSON) | NULLABLE | Serialized structured agent output |
| `error` | `TEXT` | NULLABLE | Error details if `FAILED` |
| `started_at` | `DATETIME` | NOT NULL | UTC start timestamp |
| `completed_at` | `DATETIME` | NULLABLE | UTC completion timestamp |

#### `messages`
| Column | SQL Type | Constraints | Description |
|---|---|---|---|
| `id` | `VARCHAR(36)` | PK | UUID |
| `agent_run_id` | `VARCHAR(36)` | FK -> `agent_runs.id` (CASCADE), NOT NULL, INDEX | Parent agent invocation |
| `role` | `VARCHAR(32)` | NOT NULL | `system`, `user`, `assistant`, `tool` |
| `content` | `TEXT` | NOT NULL | Message body (text or JSON string) |
| `token_count` | `INTEGER` | NULLABLE | Optional token usage for this message |
| `created_at` | `DATETIME` | NOT NULL | UTC timestamp |

#### `task_events`
| Column | SQL Type | Constraints | Description |
|---|---|---|---|
| `id` | `VARCHAR(36)` | PK | UUID (`event_id` in WS envelope) |
| `task_id` | `VARCHAR(36)` | FK -> `tasks.id` (CASCADE), NOT NULL, INDEX | Parent task |
| `sequence` | `INTEGER` | NOT NULL | 1-based monotonic counter per `task_id` |
| `event_type` | `VARCHAR(64)` | NOT NULL, INDEX | Event name from Section 6.3 |
| `payload` | `TEXT` (JSON) | NOT NULL | JSON object (`data` field in WS envelope) |
| `created_at` | `DATETIME` | NOT NULL | UTC timestamp |

**Constraint:** `UNIQUE (task_id, sequence)` and composite index `ix_task_events_task_seq (task_id, sequence)`.

#### `tool_calls`
| Column | SQL Type | Constraints | Description |
|---|---|---|---|
| `id` | `VARCHAR(36)` | PK | UUID (`call_id`) |
| `task_id` | `VARCHAR(36)` | FK -> `tasks.id` (CASCADE), NOT NULL, INDEX | Parent task |
| `agent_run_id` | `VARCHAR(36)` | FK -> `agent_runs.id` (CASCADE), NOT NULL, INDEX | Invoking agent run |
| `tool_name` | `VARCHAR(64)` | NOT NULL, INDEX | Name from Section 8.1 |
| `arguments` | `TEXT` (JSON) | NOT NULL | Validated input arguments |
| `reason` | `TEXT` | NOT NULL | Agent-supplied justification |
| `status` | `VARCHAR(32)` | NOT NULL, INDEX | `RUNNING`, `AWAITING_APPROVAL`, `SUCCESS`, `FAILED`, `DENIED` |
| `result` | `TEXT` (JSON) | NULLABLE | Tool output JSON (null if denied/crashed) |
| `error` | `TEXT` (JSON) | NULLABLE | Structured error object if failed/denied |
| `duration_ms` | `INTEGER` | NULLABLE | Execution duration in milliseconds |
| `created_at` | `DATETIME` | NOT NULL | UTC timestamp |

#### `approvals`
| Column | SQL Type | Constraints | Description |
|---|---|---|---|
| `id` | `VARCHAR(36)` | PK | UUID (`approval_id`) |
| `task_id` | `VARCHAR(36)` | FK -> `tasks.id` (CASCADE), NOT NULL, INDEX | Parent task |
| `agent_run_id` | `VARCHAR(36)` | FK -> `agent_runs.id` (CASCADE), NOT NULL, INDEX | Triggering agent run |
| `tool_call_id` | `VARCHAR(36)` | FK -> `tool_calls.id` (CASCADE), NOT NULL, UNIQUE, INDEX | Gated tool call |
| `action_type` | `VARCHAR(64)` | NOT NULL | e.g., `destructive_file_op`, `policy_exception`, `elevated_permission` |
| `summary` | `TEXT` | NOT NULL | Human-readable summary of requested operation |
| `arguments` | `TEXT` (JSON) | NOT NULL | Snapshot of proposed tool arguments |
| `status` | `VARCHAR(32)` | NOT NULL, INDEX | `PENDING`, `APPROVED`, `REJECTED`, `CANCELLED` |
| `comment` | `TEXT` | NULLABLE | Optional user decision comment |
| `created_at` | `DATETIME` | NOT NULL | UTC request timestamp |
| `resolved_at` | `DATETIME` | NULLABLE | UTC resolution timestamp |

#### `artifacts`
| Column | SQL Type | Constraints | Description |
|---|---|---|---|
| `id` | `VARCHAR(36)` | PK | UUID |
| `task_id` | `VARCHAR(36)` | FK -> `tasks.id` (CASCADE), NOT NULL, INDEX | Producing task |
| `file_path` | `VARCHAR(512)` | NOT NULL | Workspace-relative path (e.g., `src/main.py` or `.deepslate/project.zip`) |
| `artifact_type` | `VARCHAR(32)` | NOT NULL | `source_file`, `test_file`, `config`, `documentation`, `archive`, `report` |
| `size_bytes` | `INTEGER` | NOT NULL, DEFAULT `0` | File size in bytes |
| `created_at` | `DATETIME` | NOT NULL | UTC timestamp |

### 4.3 Persistence & Cascade Rules

- Deleting a `Project` cascades in DB to `tasks`, `agent_runs`, `messages`, `task_events`, `tool_calls`, `approvals`, `artifacts`, **and** the backend MUST call Amrit's `WorkspaceManager.delete_workspace(project.workspace_id)` (stopping/removing any active container first) so no orphaned Docker/filesystem resources remain.
- **Event Persistence Rule:** Every event MUST be committed to `task_events` in SQLite *before* broadcasting to WebSocket subscribers.
- **Logs & Test Storage Rule:** Execution logs and test run summaries are persisted in `tool_calls`, `task_events`, and `agent_runs` (`tester`). No separate `executions` or `test_runs` table is created for the MVP.

---

## 5. REST API Contracts

Base URL: `/api/v1`  
Content-Type: `application/json` (except binary artifact downloads).

### 5.1 Standard Envelopes & Error Format

#### Success Envelope
```json
{
  "success": true,
  "data": {},
  "message": "Operation completed successfully"
}
```

#### Error Envelope
```json
{
  "success": false,
  "error": {
    "code": "RESOURCE_NOT_FOUND",
    "message": "Task with id '550e8400-...' was not found",
    "details": {
      "resource": "task",
      "id": "550e8400-..."
    }
  }
}
```

#### Standard HTTP Status & Error Codes

| HTTP Status | `error.code` | When Used |
|---|---|---|
| `400` | `BAD_REQUEST` | Malformed path, invalid query parameter, or invalid path traversal attempt |
| `401` | `UNAUTHORIZED` | Missing, expired, or invalid JWT token; invalid login credentials |
| `403` | `FORBIDDEN` | Authenticated user does not own the project/task |
| `404` | `NOT_FOUND` | Project, task, file, or artifact does not exist |
| `409` | `INVALID_STATE_TRANSITION` / `CONFLICT` | Duplicate email, approval already resolved, or trying to cancel/retry a task in an incompatible state |
| `422` | `VALIDATION_ERROR` | Pydantic request validation failure (`details` contains field errors) |
| `500` | `INTERNAL_ERROR` | Unexpected server, database, or Docker daemon failure |

**Example `422` Validation Error:**
```json
{
  "success": false,
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Request validation failed",
    "details": [
      {
        "field": "requirement",
        "message": "String should have at least 10 characters"
      }
    ]
  }
}
```

---

### 5.2 Health & Auth Endpoints

#### `GET /api/v1/health` (Public)
**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "status": "ok",
    "database": "connected",
    "docker": "available",
    "version": "1.0.0"
  },
  "message": "Service is healthy"
}
```

#### `POST /api/v1/auth/register` (Public)
**Request:**
```json
{
  "email": "kartik@deepslate.dev",
  "password": "StrongPassword123!"
}
```
**Response `201 Created`:**
```json
{
  "success": true,
  "data": {
    "user": {
      "id": "11111111-1111-4111-8111-111111111111",
      "email": "kartik@deepslate.dev",
      "created_at": "2026-11-28T12:00:00Z"
    },
    "access_token": "eyJhbGciOiJIUzI1NiIs...",
    "token_type": "bearer"
  },
  "message": "User registered successfully"
}
```
*(Returns `409 CONFLICT` if email already exists.)*

#### `POST /api/v1/auth/login` (Public)
**Request:**
```json
{
  "email": "kartik@deepslate.dev",
  "password": "StrongPassword123!"
}
```
**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "user": {
      "id": "11111111-1111-4111-8111-111111111111",
      "email": "kartik@deepslate.dev",
      "created_at": "2026-11-28T12:00:00Z"
    },
    "access_token": "eyJhbGciOiJIUzI1NiIs...",
    "token_type": "bearer"
  },
  "message": "Login successful"
}
```

#### `GET /api/v1/auth/me` (Auth Required)
**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "id": "11111111-1111-4111-8111-111111111111",
    "email": "kartik@deepslate.dev",
    "created_at": "2026-11-28T12:00:00Z"
  },
  "message": "Authenticated user retrieved"
}
```

---

### 5.3 Project Endpoints

All project endpoints require Bearer auth and enforce `project.user_id == current_user.id`.

#### `POST /api/v1/projects`
Creates a project record and provisions an isolated workspace directory (`workspaces/{workspace_id}`).

**Request:**
```json
{
  "name": "Todo REST API",
  "description": "FastAPI CRUD service with pytest suite"
}
```
**Response `201 Created`:**
```json
{
  "success": true,
  "data": {
    "id": "22222222-2222-4222-8222-222222222222",
    "user_id": "11111111-1111-4111-8111-111111111111",
    "name": "Todo REST API",
    "description": "FastAPI CRUD service with pytest suite",
    "workspace_id": "22222222-2222-4222-8222-222222222222",
    "created_at": "2026-11-28T12:01:00Z"
  },
  "message": "Project created"
}
```

#### `GET /api/v1/projects`
Lists projects owned by the authenticated user (newest first).  
**Query Params:** `limit` (int, default `20`, max `100`), `offset` (int, default `0`).

**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "items": [
      {
        "id": "22222222-2222-4222-8222-222222222222",
        "user_id": "11111111-1111-4111-8111-111111111111",
        "name": "Todo REST API",
        "description": "FastAPI CRUD service with pytest suite",
        "workspace_id": "22222222-2222-4222-8222-222222222222",
        "created_at": "2026-11-28T12:01:00Z"
      }
    ],
    "total": 1,
    "limit": 20,
    "offset": 0
  },
  "message": "Projects retrieved"
}
```

#### `GET /api/v1/projects/{project_id}`
**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "id": "22222222-2222-4222-8222-222222222222",
    "user_id": "11111111-1111-4111-8111-111111111111",
    "name": "Todo REST API",
    "description": "FastAPI CRUD service with pytest suite",
    "workspace_id": "22222222-2222-4222-8222-222222222222",
    "created_at": "2026-11-28T12:01:00Z"
  },
  "message": "Project retrieved"
}
```

#### `PATCH /api/v1/projects/{project_id}`
**Request:**
```json
{
  "name": "Todo REST API v2",
  "description": "Updated description"
}
```
**Response `200 OK`:** Returns updated project object in `data`.

#### `DELETE /api/v1/projects/{project_id}`
Stops active containers for the project, deletes the workspace directory, and deletes the project + cascaded DB records.

**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "deleted_project_id": "22222222-2222-4222-8222-222222222222"
  },
  "message": "Project and workspace deleted"
}
```

---

### 5.4 Task Endpoints

#### `POST /api/v1/projects/{project_id}/tasks`
Creates a persistent task, emits `task.created`, and queues it (`QUEUED`) for the in-process `asyncio` orchestrator worker. This is the single task creation and queueing endpoint.

**Request:**
```json
{
  "requirement": "Build a Python FastAPI todo service with SQLite persistence and pytest unit tests.",
  "model_preference": "gemini/gemini-2.5-pro"
}
```
*(Note: `model_preference` is optional; omit or pass `null` to use orchestrator default routing.)*

**Response `201 Created`:**
```json
{
  "success": true,
  "data": {
    "task_id": "33333333-3333-4333-8333-333333333333",
    "project_id": "22222222-2222-4222-8222-222222222222",
    "status": "QUEUED",
    "requirement": "Build a Python FastAPI todo service with SQLite persistence and pytest unit tests.",
    "model_preference": "gemini/gemini-2.5-pro",
    "retry_count": 0,
    "debug_cycle_count": 0,
    "created_at": "2026-11-28T12:02:00Z",
    "updated_at": "2026-11-28T12:02:00Z"
  },
  "message": "Task created and queued"
}
```

#### `GET /api/v1/projects/{project_id}/tasks`
Lists all tasks belonging to a project (newest first).  
**Query Params:** `limit` (default `20`), `offset` (default `0`).

**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "items": [
      {
        "task_id": "33333333-3333-4333-8333-333333333333",
        "project_id": "22222222-2222-4222-8222-222222222222",
        "status": "DEVELOPING",
        "requirement": "Build a Python FastAPI todo service...",
        "model_preference": "gemini/gemini-2.5-pro",
        "retry_count": 0,
        "debug_cycle_count": 0,
        "error_message": null,
        "created_at": "2026-11-28T12:02:00Z",
        "updated_at": "2026-11-28T12:02:15Z"
      }
    ],
    "total": 1,
    "limit": 20,
    "offset": 0
  },
  "message": "Project tasks retrieved"
}
```

#### `GET /api/v1/tasks/{task_id}`
**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "task_id": "33333333-3333-4333-8333-333333333333",
    "project_id": "22222222-2222-4222-8222-222222222222",
    "status": "TESTING",
    "requirement": "Build a Python FastAPI todo service...",
    "model_preference": "gemini/gemini-2.5-pro",
    "retry_count": 0,
    "debug_cycle_count": 1,
    "error_message": null,
    "created_at": "2026-11-28T12:02:00Z",
    "updated_at": "2026-11-28T12:03:10Z"
  },
  "message": "Task retrieved"
}
```

#### `POST /api/v1/tasks/{task_id}/cancel`
Cancels an active or queued task. Returns `409 CONFLICT` if already `COMPLETED`, `FAILED`, or `CANCELLED`.

**Request:** `{}` (empty body or omitted)  
**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "task_id": "33333333-3333-4333-8333-333333333333",
    "status": "CANCELLED",
    "updated_at": "2026-11-28T12:03:20Z"
  },
  "message": "Task cancellation requested"
}
```

#### `POST /api/v1/tasks/{task_id}/retry`
Re-queues a `FAILED` task from its last persisted checkpoint (resetting retry counters). Returns `409 CONFLICT` if `status != "FAILED"`.

**Request:** `{}` (empty body or optional `{"from_scratch": false}`)  
**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "task_id": "33333333-3333-4333-8333-333333333333",
    "status": "QUEUED",
    "retry_count": 0,
    "debug_cycle_count": 0,
    "updated_at": "2026-11-28T12:05:00Z"
  },
  "message": "Task re-queued for execution"
}
```

#### `GET /api/v1/tasks/{task_id}/events`
Retrieves persistent activity history in ascending `sequence` order. Used on initial load and WebSocket reconnection catch-up.  
**Query Params:** `after_sequence` (int, default `0`), `limit` (int, default `100`, max `500`).

**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "task_id": "33333333-3333-4333-8333-333333333333",
    "events": [
      {
        "event_id": "44444444-4444-4444-8444-444444444444",
        "task_id": "33333333-3333-4333-8333-333333333333",
        "sequence": 1,
        "type": "task.created",
        "timestamp": "2026-11-28T12:02:00Z",
        "data": {
          "project_id": "22222222-2222-4222-8222-222222222222",
          "status": "QUEUED"
        }
      }
    ],
    "last_sequence": 1
  },
  "message": "Task events retrieved"
}
```

#### `GET /api/v1/tasks/{task_id}/agents`
Retrieves all `agent_runs` for the task ordered by `started_at` ascending.

**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "task_id": "33333333-3333-4333-8333-333333333333",
    "agent_runs": [
      {
        "id": "55555555-5555-4555-8555-555555555555",
        "task_id": "33333333-3333-4333-8333-333333333333",
        "agent_name": "planner",
        "status": "COMPLETED",
        "model_used": "gemini/gemini-2.5-pro",
        "output": {
          "summary": "FastAPI todo service with 4 endpoints and pytest coverage",
          "steps": [
            { "id": 1, "title": "Define SQLite models and schema", "target_files": ["src/models.py"] }
          ]
        },
        "error": null,
        "started_at": "2026-11-28T12:02:01Z",
        "completed_at": "2026-11-28T12:02:06Z"
      }
    ]
  },
  "message": "Agent runs retrieved"
}
```

#### `GET /api/v1/tasks/{task_id}/approvals`
Lists all approval requests (pending and resolved) for a task, ordered by `created_at` ascending.

**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "task_id": "33333333-3333-4333-8333-333333333333",
    "approvals": [
      {
        "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        "task_id": "33333333-3333-4333-8333-333333333333",
        "agent_run_id": "55555555-5555-4555-8555-555555555555",
        "tool_call_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        "action_type": "destructive_file_op",
        "summary": "Delete legacy source file src/old_handler.py",
        "arguments": { "path": "src/old_handler.py" },
        "status": "PENDING",
        "comment": null,
        "created_at": "2026-11-28T12:03:00Z",
        "resolved_at": null
      }
    ]
  },
  "message": "Approvals retrieved"
}
```

#### `POST /api/v1/tasks/{task_id}/approvals/{approval_id}`
Approves or rejects a `PENDING` approval request. Returns `409 CONFLICT` if the task is not `AWAITING_APPROVAL` or the approval is already resolved.

**Request:**
```json
{
  "decision": "approved",
  "comment": "Safe to remove obsolete handler"
}
```
*(Allowed `decision` values: `"approved"` or `"rejected"`. `comment` is optional.)*

**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    "task_id": "33333333-3333-4333-8333-333333333333",
    "status": "APPROVED",
    "comment": "Safe to remove obsolete handler",
    "task_status": "DEVELOPING",
    "resolved_at": "2026-11-28T12:03:15Z"
  },
  "message": "Approval decision recorded"
}
```

#### `GET /api/v1/tasks/{task_id}/artifacts`
Lists deliverables produced by the task.

**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "task_id": "33333333-3333-4333-8333-333333333333",
    "artifacts": [
      {
        "id": "66666666-6666-4666-8666-666666666666",
        "task_id": "33333333-3333-4333-8333-333333333333",
        "file_path": "src/main.py",
        "artifact_type": "source_file",
        "size_bytes": 1420,
        "download_url": "/api/v1/tasks/33333333-3333-4333-8333-333333333333/artifacts/66666666-6666-4666-8666-666666666666/download",
        "created_at": "2026-11-28T12:04:00Z"
      },
      {
        "id": "77777777-7777-4777-8777-777777777777",
        "task_id": "33333333-3333-4333-8333-333333333333",
        "file_path": ".deepslate/project.zip",
        "artifact_type": "archive",
        "size_bytes": 18432,
        "download_url": "/api/v1/tasks/33333333-3333-4333-8333-333333333333/artifacts/77777777-7777-4777-8777-777777777777/download",
        "created_at": "2026-11-28T12:04:05Z"
      }
    ]
  },
  "message": "Artifacts retrieved"
}
```

#### `GET /api/v1/tasks/{task_id}/artifacts/{artifact_id}/download`
Streams the artifact file bytes (`application/zip` for archive or `application/octet-stream` / `text/plain` with `Content-Disposition: attachment`).

---

### 5.5 Execution Logs, Tests & File Endpoints

*(Note: `POST /api/v1/tasks/{task_id}/execute` has been intentionally omitted to avoid duplicate execution endpoints; tasks are queued on `POST /api/v1/projects/{project_id}/tasks` and retried via `POST /api/v1/tasks/{task_id}/retry`.)*

#### `GET /api/v1/tasks/{task_id}/logs`
Retrieves recorded execution command logs from `tool_calls` (`tool_name` in `["execute_command", "run_tests"]`) supplemented by `task_events` stdout/stderr chunks.  
**Query Params:** `limit` (default `50`), `offset` (default `0`).

**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "task_id": "33333333-3333-4333-8333-333333333333",
    "executions": [
      {
        "execution_id": "88888888-8888-4888-8888-888888888888",
        "tool_name": "execute_command",
        "command": "pytest -q",
        "status": "SUCCESS",
        "exit_code": 0,
        "stdout": "4 passed in 0.42s\n",
        "stderr": "",
        "duration_ms": 510,
        "started_at": "2026-11-28T12:03:05Z"
      }
    ]
  },
  "message": "Execution logs retrieved"
}
```

#### `GET /api/v1/tasks/{task_id}/tests`
Retrieves structured test run summaries derived from `run_tests` tool calls and `Tester` agent outputs.

**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "task_id": "33333333-3333-4333-8333-333333333333",
    "test_runs": [
      {
        "execution_id": "99999999-9999-4999-8999-999999999999",
        "framework": "pytest",
        "status": "PASSED",
        "passed": 4,
        "failed": 0,
        "skipped": 0,
        "total": 4,
        "duration_ms": 510,
        "stdout": "4 passed in 0.42s\n",
        "stderr": "",
        "failures": [],
        "executed_at": "2026-11-28T12:03:05Z"
      }
    ]
  },
  "message": "Test results retrieved"
}
```

#### `GET /api/v1/projects/{project_id}/files`
Lists files inside `workspaces/{workspace_id}` (excluding `.deepslate/` internal metadata unless `include_internal=true` is omitted/forbidden; MVP excludes `.deepslate/`).  
**Query Params:** `path` (optional relative directory, default `""`).

**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "project_id": "22222222-2222-4222-8222-222222222222",
    "root_path": "",
    "entries": [
      { "path": "src", "name": "src", "type": "directory", "size_bytes": null },
      { "path": "src/main.py", "name": "main.py", "type": "file", "size_bytes": 1420 },
      { "path": "tests/test_main.py", "name": "test_main.py", "type": "file", "size_bytes": 640 }
    ]
  },
  "message": "Project files listed"
}
```

#### `GET /api/v1/projects/{project_id}/files/content`
Reads a single text file from the project workspace.  
**Query Params:** `path` (required relative file path, e.g., `?path=src/main.py`).

**Response `200 OK`:**
```json
{
  "success": true,
  "data": {
    "project_id": "22222222-2222-4222-8222-222222222222",
    "path": "src/main.py",
    "content": "from fastapi import FastAPI\n\napp = FastAPI()\n",
    "size_bytes": 45,
    "encoding": "utf-8"
  },
  "message": "File content retrieved"
}
```

---

## 6. WebSocket Connection & Event Formats

### 6.1 Connection Protocol

- **Endpoint:** `ws://<host>/ws/tasks/{task_id}?token=<jwt_access_token>`
- **Optional Query Param:** `after_sequence=<int>` (if provided, backend immediately replays persisted `task_events` with `sequence > after_sequence` before streaming live events; alternatively frontend calls `GET /api/v1/tasks/{task_id}/events?after_sequence=...`).
- **Direction:** Server -> Client for task events. Client -> Server supports `{"type": "ping"}` -> Server responds `{"type": "pong"}` for connection liveness.
- **Close Codes:**
  - `4001`: Invalid or expired JWT token.
  - `4003`: User does not own this task's project.
  - `4004`: Task not found.

### 6.2 Standard Event Envelope

Every WebSocket message (except `"pong"`) uses this exact envelope, matching `task_events` rows in SQLite:

```json
{
  "event_id": "44444444-4444-4444-8444-444444444444",
  "task_id": "33333333-3333-4333-8333-333333333333",
  "sequence": 7,
  "type": "tool.completed",
  "timestamp": "2026-11-28T12:02:18Z",
  "data": {}
}
```

### 6.3 Supported Event Types & `data` Payloads

All 19 supported event types:

| # | `type` | `data` Fields |
|---|---|---|
| 1 | `task.created` | `{ "project_id": UUID, "status": "QUEUED", "requirement": str }` |
| 2 | `task.status_changed` | `{ "previous_status": TaskStatus, "new_status": TaskStatus, "reason": str \| null }` |
| 3 | `agent.started` | `{ "agent_run_id": UUID, "agent_name": AgentName }` |
| 4 | `agent.completed` | `{ "agent_run_id": UUID, "agent_name": AgentName, "duration_ms": int, "summary": str }` |
| 5 | `agent.failed` | `{ "agent_run_id": UUID, "agent_name": AgentName, "error_code": str, "message": str }` |
| 6 | `llm.request_started` | `{ "agent_run_id": UUID, "agent_name": AgentName, "model": str, "provider": str }` |
| 7 | `llm.response_received` | `{ "agent_run_id": UUID, "model": str, "provider": str, "latency_ms": int, "prompt_tokens": int, "completion_tokens": int, "total_tokens": int }` |
| 8 | `tool.started` | `{ "call_id": UUID, "agent_run_id": UUID, "tool_name": ToolName, "reason": str, "arguments_preview": object }` |
| 9 | `tool.completed` | `{ "call_id": UUID, "agent_run_id": UUID, "tool_name": ToolName, "duration_ms": int, "result_summary": object }` |
| 10 | `tool.failed` | `{ "call_id": UUID, "agent_run_id": UUID, "tool_name": ToolName, "status": "failed" \| "denied", "error_code": str, "message": str, "duration_ms": int }` |
| 11 | `approval.requested` | `{ "approval_id": UUID, "call_id": UUID, "agent_run_id": UUID, "tool_name": ToolName, "action_type": str, "summary": str, "arguments_preview": object }` |
| 12 | `approval.resolved` | `{ "approval_id": UUID, "call_id": UUID, "decision": "approved" \| "rejected", "comment": str \| null }` |
| 13 | `execution.stdout` | `{ "execution_id": UUID, "call_id": UUID \| null, "chunk": str }` |
| 14 | `execution.stderr` | `{ "execution_id": UUID, "call_id": UUID \| null, "chunk": str }` |
| 15 | `test.started` | `{ "execution_id": UUID, "framework": str, "command": str }` |
| 16 | `test.completed` | `{ "execution_id": UUID, "framework": str, "status": "PASSED" \| "FAILED" \| "ERROR", "passed": int, "failed": int, "skipped": int, "duration_ms": int }` |
| 17 | `task.completed` | `{ "project_id": UUID, "artifact_count": int, "duration_ms": int }` |
| 18 | `task.failed` | `{ "error_code": str, "message": str, "failed_stage": TaskStatus }` |
| 19 | `task.cancelled` | `{ "cancelled_from_status": TaskStatus, "reason": str }` |

**Activity Authenticity Rule:** The frontend MUST render timeline entries, active agent badges, tool status, test outcomes, and file updates strictly from received/persisted events—never from guessed timers or hardcoded workflow progress.

---

## 7. Agent-to-Orchestrator & LLM Gateway Contracts

### 7.1 Backend <-> Orchestrator & Worker Interface (Aman <-> Kartik)

1. **In-Process `asyncio` Worker (`Aman`):**
   - Started and stopped inside FastAPI's `lifespan` context manager (`backend/main.py`).
   - On startup, sweeps any interrupted active tasks (`PLANNING`..`REVIEWING`, `EXECUTING`, `AWAITING_APPROVAL`), transitions them to `FAILED` (`error_code = "SERVER_RESTART_INTERRUPTED"`), preserves `checkpoint_data`, and persists `task.status_changed` + `task.failed` events.
   - Polls SQLite (with `asyncio.Event` wakeup on task creation/retry) for the oldest `QUEUED` task and invokes:
     `await orchestrator.run_task(task_id: UUID) -> None`
   - Blocking Docker SDK calls run via `asyncio.to_thread` so the FastAPI event loop and WebSocket broadcasts remain non-blocking.
2. **State, Approval & Event Callbacks (`Kartik -> Aman`):**
   - Orchestrator MUST NOT import FastAPI routes or raw SQLAlchemy sessions directly into agents. Instead, the orchestrator uses Aman's repository/service interface:
     - `task_repo.get_task(task_id) -> TaskRecord`
     - `task_repo.transition_status(task_id, new_status, reason=None, error_message=None) -> TaskEvent`
     - `task_repo.save_checkpoint(task_id, checkpoint_data: dict) -> None`
     - `task_repo.is_cancellation_requested(task_id) -> bool`
     - `agent_run_repo.create_run(task_id, agent_name, input_data, model_used) -> AgentRunRecord`
     - `agent_run_repo.complete_run(agent_run_id, output_data) -> None` / `fail_run(agent_run_id, error)`
     - `message_repo.add_message(agent_run_id, role, content, token_count=None) -> None`
     - `tool_call_repo.record_call(...)` & `artifact_repo.create_artifact(...)`
     - `approval_repo.create_approval(...)` & `approval_repo.wait_for_decision(approval_id) -> ApprovalRecord`
     - `event_publisher.publish(task_id, event_type, data) -> TaskEvent` *(commits to `task_events` first, then broadcasts in-process to WebSocket subscribers)*

### 7.2 Agent Execution Interface (`backend/services/` <-> `backend/agents/`)

Every agent implements:
```python
class BaseAgent(Protocol):
    name: AgentName
    async def execute(self, context: AgentContext) -> AgentResult: ...
```

- **`AgentContext` Fields (`ARCHITECTURE.md` Section 4.6):**
  - `task_id: UUID`
  - `project_id: UUID`
  - `workspace_id: str`
  - `agent_run_id: UUID`
  - `user_requirement: str`
  - `current_state: TaskStatus`
  - `architecture: ArchitectOutput | None`
  - `implementation_plan: PlannerOutput | None`
  - `previous_agent_outputs: dict[str, Any]`
  - `execution_history: list[ExecutionSummary]`
  - `available_tools: list[ToolDefinition]`
  - `constraints: AgentConstraints` (`max_tool_calls`, `max_debug_cycles`, `timeout_seconds`)

- **Structured Agent Output Schemas:**
  - **`PlannerOutput`:** `summary`, `requirements_analysis`, `steps` (`step_id`, `title`, `description`, `target_files`), `acceptance_criteria`.
  - **`ArchitectOutput`:** `tech_stack` (`language`, `framework`, `test_framework`, `dependencies`), `directory_structure`, `files` (`path`, `purpose`, `interfaces`), `entrypoint`, `run_command`, `test_command`.
  - **`DeveloperOutput`:** `summary`, `files_created` (`list[str]`), `files_updated` (`list[str]`), `files_deleted` (`list[str]`), `notes`.
  - **`TesterOutput`:** `summary`, `passed: bool`, `total: int`, `passed_count: int`, `failed_count: int`, `skipped_count: int`, `failures` (`test_name`, `file_path`, `error_message`), `recommendation` (`"complete" | "debug"`).
  - **`DebuggerOutput`:** `root_cause`, `affected_files` (`list[str]`), `fix_plan`, `files_modified` (`list[str]`), `ready_for_retest: bool`.
  - **`ReviewerOutput`:** `approved: bool`, `score` (optional int), `findings` (`list[str]`), `required_changes` (`list[str]`).

### 7.3 Unified LLM Gateway Contract (`backend/agents/` <-> `backend/llm/`)

Agents NEVER import `google-generativeai`, `groq`, or `ollama` SDKs directly. All calls go through:
`await llm_gateway.generate(request: LLMRequest) -> LLMResponse`

- **Request (`LLMRequest`):** `model` (str, optional — uses agent default or `task.model_preference`), `messages` (`list[LLMMessage]`), `temperature` (`float = 0.2`), `max_tokens` (`int = 4096`), `response_format` (`"text" | "json"`), `output_schema` (optional Pydantic model name/schema for structured adapters), `timeout` (`int = 60`), `task_id` (`UUID`), `agent_id` (`UUID` — `agent_run_id`).
- **Response (`LLMResponse`):** `content` (`str | dict`), `provider` (`"gemini" | "groq" | "ollama"`), `model` (`str`), `usage` (`prompt_tokens`, `completion_tokens`, `total_tokens`), `latency_ms` (`int`), `finish_reason` (`"stop" | "length" | "error"`).
- **Provider-Specific Structured Output Adapters & Retries:**
  - LiteLLM provides base provider transport, wrapped by provider-specific structured output adapters (`GeminiAdapter`, `GroqAdapter`, `OllamaAdapter`) that apply each provider's optimal JSON/schema mode.
  - Outputs are validated against the target Pydantic schema (e.g., `PlannerOutput`, `ArchitectOutput`, `TesterOutput`, `DebuggerOutput`).
  - On schema validation failure, the gateway performs controlled retries (up to `MAX_OPERATION_RETRIES = 3`, appending Pydantic validation errors to a repair prompt) before falling back to the secondary provider or raising `LLMGatewayError`.
  - Emits `llm.request_started` and `llm.response_received` events via `event_publisher`.

---

## 8. Agent-to-Tool & Execution Engine Contracts

### 8.1 Tool Registry & Invocation Contract (Kartik <-> Amrit)

Public interface: `await tool_registry.invoke(request: ToolRequest, agent_name: AgentName) -> ToolResponse`

- **Pipeline (enforced server-side on every call):**
  1. Emit `tool.started` and persist `tool_calls` row (`status="RUNNING"`).
  2. Validate `tool_name` exists and `arguments` match the tool's Pydantic schema.
  3. Check `PERMISSION_MATRIX[agent_name][tool_name]` (deny immediately if disallowed).
  4. Validate workspace path / command allowlist / file size limits.
  5. If unauthorized -> persist `status="DENIED"`, emit `tool.failed`, return `ToolResponse(status="denied")`.
  6. If operation requires human approval (e.g., destructive `delete_file` or policy exception) -> persist `tool_calls.status="AWAITING_APPROVAL"`, insert `approvals` row (`status="PENDING"`), transition task to `AWAITING_APPROVAL`, emit `approval.requested`, and suspend until user resolves via REST API (`approval.resolved`). If rejected -> persist `status="DENIED"`, emit `tool.failed`, return `ToolResponse(status="denied")`.
  7. Execute via Amrit's `docker/` (`filesystem.py`, `command_executor.py`, `test_runner.py`).
  8. Persist result/error and `duration_ms` in `tool_calls`, emit `tool.completed` or `tool.failed`, return `ToolResponse`.

### 8.2 Server-Side Permission Matrix

| Tool | `planner` | `architect` | `developer` | `tester` | `debugger` | `reviewer` |
|---|---|---|---|---|---|---|
| `read_file` | Allowed | Allowed | Allowed | Allowed | Allowed | Allowed |
| `list_files` | Allowed | Allowed | Allowed | Allowed | Allowed | Allowed |
| `create_file` | Denied | Denied | Allowed | Denied | Allowed | Denied |
| `update_file` | Denied | Denied | Allowed | Denied | Allowed | Denied |
| `delete_file` | Denied | Denied | Restricted* | Denied | Restricted* | Denied |
| `execute_command` | Denied | Denied | Restricted** | Allowed** | Restricted** | Denied |
| `run_tests` | Denied | Denied | Denied | Allowed | Allowed | Denied |
| `get_execution_logs` | Allowed | Allowed | Allowed | Allowed | Allowed | Allowed |

- \*`delete_file` Restricted: Cannot delete `.deepslate/*` or workspace root; must remain inside `workspaces/{workspace_id}/`. Deleting existing source/config files triggers `AWAITING_APPROVAL` via `approvals`.
- \*\*`execute_command` Restricted: Only allowlisted executables (`python`, `pytest`, `node`, `npx` local-only, and offline `pip --no-index` / `npm --offline` against prebuilt caches) with validated arguments; shell chaining (`&&`, `;`, `|`, `` ` ``, `$(...)`) is rejected (`shell=False`). Online package installation is disabled.

### 8.3 Tool Input & Output Schemas (All 8 Tools)

Every invocation wraps inputs in `ToolRequest` (`call_id`, `task_id`, `agent_run_id`, `tool_name`, `arguments`, `reason`) and receives `ToolResponse` (`call_id`, `status`, `result`, `error`, `duration_ms`).

| Tool Name | `arguments` Schema | `result` Schema (on `status="success"`) |
|---|---|---|
| `create_file` | `path: str`, `content: str`, `overwrite: bool = false` | `path: str`, `size_bytes: int`, `created: bool` |
| `read_file` | `path: str`, `start_line: int \| null`, `end_line: int \| null` | `path: str`, `content: str`, `total_lines: int`, `size_bytes: int` |
| `update_file` | `path: str`, `content: str` | `path: str`, `size_bytes: int`, `updated: bool` |
| `list_files` | `path: str = ""`, `recursive: bool = true` | `root: str`, `entries: list[{path, name, type, size_bytes}]` |
| `delete_file` | `path: str` | `path: str`, `deleted: bool` |
| `execute_command` | `command: str`, `args: list[str] = []`, `working_dir: str = "."`, `timeout_seconds: int = 120` | `execution_id: UUID`, `exit_code: int`, `stdout: str`, `stderr: str`, `duration_ms: int`, `timed_out: bool` |
| `run_tests` | `framework: "pytest" \| "npm_test" \| "auto" = "auto"`, `target: str \| null = null`, `timeout_seconds: int = 120` | `execution_id: UUID`, `framework: str`, `status: "PASSED" \| "FAILED" \| "ERROR"`, `counts_known: bool`, `passed: int \| null`, `failed: int \| null`, `skipped: int \| null`, `total: int \| null`, `stdout: str`, `stderr: str`, `duration_ms: int` |
| `get_execution_logs` | `execution_id: UUID \| null = null`, `limit: int = 10` | `logs: list[{execution_id, command, exit_code, stdout, stderr, status, started_at}]` |

### 8.4 Filesystem & Docker Security Constraints

- **Path Canonicalization:** Resolve `(workspace_root / relative_path).resolve()` and verify it is strictly inside `workspace_root.resolve()`. Reject `..`, leading `/`, null bytes, `.deepslate` writes from agents, and symlinks pointing outside `workspace_root`.
- **File Limits:** Max single file size `1 MB` (`1_048_576` bytes); max workspace disk size `500 MB`.
- **Docker Container Limits (MVP defaults):**
  - Base Image: Prebuilt `DOCKER_SANDBOX_IMAGE` (`deepslate-sandbox:latest` under `docker/`) containing Python 3.11, Node 20, FastAPI, SQLAlchemy, Pydantic, pytest, uvicorn, and common dependencies.
  - CPU: `2.0` cores (`nano_cpus=2_000_000_000`)
  - Memory: `2 GB` (`mem_limit="2g"`)
  - Timeout: `120` seconds default (`EXECUTION_TIMEOUT_SECONDS`, max `300` seconds)
  - User: Non-root UID/GID inside container
  - Privileges: `privileged=False`, `cap_drop=["ALL"]`, `security_opt=["no-new-privileges"]`
  - Mounts: Only `workspaces/{workspace_id}:/workspace:rw`
  - Network: `network_mode="none"` (enforced on all execution containers; no unrestricted network access)

### 8.5 Execution Engine Internal Python Interfaces (Amrit's `docker/` Module)

- **`WorkspaceManager`:**
  - `create_workspace(workspace_id: str) -> WorkspaceInfo` (creates `src/`, `tests/`, `docs/`, `generated/`, `.deepslate/`)
  - `delete_workspace(workspace_id: str) -> None` (stops containers + removes directory)
  - `package_artifacts(workspace_id: str, task_id: UUID) -> ArtifactBundle` (produces `.deepslate/project.zip` excluding `.deepslate/` itself)
- **`FilesystemManager`:**
  - `create_file(workspace_id, path, content, overwrite=False)`
  - `read_file(workspace_id, path, start_line=None, end_line=None)`
  - `update_file(workspace_id, path, content)`
  - `list_files(workspace_id, path="", recursive=True)`
  - `delete_file(workspace_id, path)`
- **`CommandExecutor` (`docker/command_executor.py`):**
  - `execute(request: ExecutionRequest, on_output: Callable[[str, str], Awaitable[None]] | None = None) -> ExecutionResult`
- **`TestRunner` (`docker/test_runner.py`):**
  - `run_tests(workspace_id: str, request: TestRunRequest, on_output: ... = None) -> TestRunResult`

---

## 9. Shared Data Contracts: Python Pydantic Models

*(Contract specification for Aman, Kartik, and Amrit — place in `backend/schemas/` during implementation.)*

```python
from datetime import datetime
from enum import Enum
from typing import Any, Generic, Literal, TypeVar
from uuid import UUID
from pydantic import BaseModel, ConfigDict, EmailStr, Field

T = TypeVar("T")


class TaskStatus(str, Enum):
    PENDING = "PENDING"
    QUEUED = "QUEUED"
    PLANNING = "PLANNING"
    ARCHITECTING = "ARCHITECTING"
    DEVELOPING = "DEVELOPING"
    EXECUTING = "EXECUTING"
    TESTING = "TESTING"
    DEBUGGING = "DEBUGGING"
    REVIEWING = "REVIEWING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class AgentName(str, Enum):
    PLANNER = "planner"
    ARCHITECT = "architect"
    DEVELOPER = "developer"
    TESTER = "tester"
    DEBUGGER = "debugger"
    REVIEWER = "reviewer"


class AgentRunStatus(str, Enum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class ToolName(str, Enum):
    CREATE_FILE = "create_file"
    READ_FILE = "read_file"
    UPDATE_FILE = "update_file"
    LIST_FILES = "list_files"
    DELETE_FILE = "delete_file"
    EXECUTE_COMMAND = "execute_command"
    RUN_TESTS = "run_tests"
    GET_EXECUTION_LOGS = "get_execution_logs"


class ToolStatus(str, Enum):
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    SUCCESS = "success"
    FAILED = "failed"
    DENIED = "denied"


class ApprovalStatus(str, Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"


class ArtifactType(str, Enum):
    SOURCE_FILE = "source_file"
    TEST_FILE = "test_file"
    CONFIG = "config"
    DOCUMENTATION = "documentation"
    ARCHIVE = "archive"
    REPORT = "report"


class EventType(str, Enum):
    TASK_CREATED = "task.created"
    TASK_STATUS_CHANGED = "task.status_changed"
    AGENT_STARTED = "agent.started"
    AGENT_COMPLETED = "agent.completed"
    AGENT_FAILED = "agent.failed"
    LLM_REQUEST_STARTED = "llm.request_started"
    LLM_RESPONSE_RECEIVED = "llm.response_received"
    TOOL_STARTED = "tool.started"
    TOOL_COMPLETED = "tool.completed"
    TOOL_FAILED = "tool.failed"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_RESOLVED = "approval.resolved"
    EXECUTION_STDOUT = "execution.stdout"
    EXECUTION_STDERR = "execution.stderr"
    TEST_STARTED = "test.started"
    TEST_COMPLETED = "test.completed"
    TASK_COMPLETED = "task.completed"
    TASK_FAILED = "task.failed"
    TASK_CANCELLED = "task.cancelled"


# --- Standard API Envelopes ---

class ErrorDetail(BaseModel):
    code: str
    message: str
    details: Any | None = None


class ApiSuccessResponse(BaseModel, Generic[T]):
    success: Literal[True] = True
    data: T
    message: str


class ApiErrorResponse(BaseModel):
    success: Literal[False] = False
    error: ErrorDetail


# --- Auth & Users ---

class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    email: EmailStr
    created_at: datetime


class AuthTokenResponse(BaseModel):
    user: UserResponse
    access_token: str
    token_type: Literal["bearer"] = "bearer"


# --- Projects & Files ---

class CreateProjectRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)


class UpdateProjectRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)


class ProjectResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    user_id: UUID
    name: str
    description: str | None
    workspace_id: str
    created_at: datetime


class FileEntry(BaseModel):
    path: str
    name: str
    type: Literal["file", "directory"]
    size_bytes: int | None = None


class FileContentResponse(BaseModel):
    project_id: UUID
    path: str
    content: str
    size_bytes: int
    encoding: str = "utf-8"


# --- Tasks, Agents, Events & Artifacts ---

class CreateTaskRequest(BaseModel):
    requirement: str = Field(min_length=10, max_length=10000)
    model_preference: str | None = Field(default=None, max_length=64)


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approved", "rejected"]
    comment: str | None = Field(default=None, max_length=1000)


class ApprovalRequestResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    task_id: UUID
    agent_run_id: UUID
    tool_call_id: UUID
    action_type: str
    summary: str
    arguments: dict[str, Any]
    status: ApprovalStatus
    comment: str | None = None
    created_at: datetime
    resolved_at: datetime | None = None


class ApprovalDecisionResponse(BaseModel):
    id: UUID
    task_id: UUID
    status: ApprovalStatus
    comment: str | None = None
    task_status: TaskStatus
    resolved_at: datetime


class TaskResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    task_id: UUID
    project_id: UUID
    status: TaskStatus
    requirement: str
    model_preference: str | None = None
    retry_count: int = 0
    debug_cycle_count: int = 0
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime


class TaskEventEnvelope(BaseModel):
    event_id: UUID
    task_id: UUID
    sequence: int = Field(ge=1)
    type: EventType
    timestamp: datetime
    data: dict[str, Any]


class AgentRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    task_id: UUID
    agent_name: AgentName
    status: AgentRunStatus
    model_used: str | None = None
    output: dict[str, Any] | None = None
    error: str | None = None
    started_at: datetime
    completed_at: datetime | None = None


class ArtifactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    task_id: UUID
    file_path: str
    artifact_type: ArtifactType
    size_bytes: int
    download_url: str
    created_at: datetime


# --- LLM Gateway & Agent Context ---

class LLMMessage(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str


class LLMRequest(BaseModel):
    model: str
    messages: list[LLMMessage]
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int = Field(default=4096, ge=1, le=32768)
    response_format: Literal["text", "json"] = "text"
    output_schema: str | None = None
    timeout: int = Field(default=60, ge=5, le=300)
    task_id: UUID
    agent_id: UUID


class LLMUsage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class LLMResponse(BaseModel):
    content: str | dict[str, Any]
    provider: str
    model: str
    usage: LLMUsage
    latency_ms: int
    finish_reason: str


class AgentContext(BaseModel):
    task_id: UUID
    project_id: UUID
    workspace_id: str
    agent_run_id: UUID
    user_requirement: str
    current_state: TaskStatus
    architecture: dict[str, Any] | None = None
    implementation_plan: dict[str, Any] | None = None
    previous_agent_outputs: dict[str, Any] = Field(default_factory=dict)
    execution_history: list[dict[str, Any]] = Field(default_factory=list)
    available_tools: list[ToolName] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)


class AgentResult(BaseModel):
    agent_name: AgentName
    success: bool
    output: dict[str, Any]
    error: str | None = None


# --- Tool & Docker Execution Contracts ---

class ToolRequest(BaseModel):
    call_id: UUID
    task_id: UUID
    agent_run_id: UUID
    tool_name: ToolName
    arguments: dict[str, Any]
    reason: str = Field(min_length=1, max_length=500)


class ToolResponse(BaseModel):
    call_id: UUID
    status: ToolStatus
    result: dict[str, Any] = Field(default_factory=dict)
    error: ErrorDetail | None = None
    duration_ms: int = Field(ge=0)


class ExecutionRequest(BaseModel):
    execution_id: UUID
    workspace_id: str
    command: str
    args: list[str] = Field(default_factory=list)
    working_dir: str = "."
    timeout_seconds: int = Field(default=120, ge=1, le=300)


class ExecutionResult(BaseModel):
    execution_id: UUID
    command: str
    exit_code: int
    stdout: str
    stderr: str
    started_at: datetime
    completed_at: datetime
    duration_ms: int
    status: Literal["SUCCESS", "FAILED", "TIMEOUT", "ERROR"]


class TestRunRequest(BaseModel):
    execution_id: UUID
    workspace_id: str
    framework: Literal["pytest", "npm_test", "auto"] = "auto"
    target: str | None = None
    timeout_seconds: int = Field(default=120, ge=1, le=300)


class TestRunResult(BaseModel):
    execution_id: UUID
    framework: str
    status: Literal["PASSED", "FAILED", "ERROR"]
    counts_known: bool = True
    passed: int | None = None
    failed: int | None = None
    skipped: int | None = None
    total: int | None = None
    stdout: str = ""
    stderr: str = ""
    failures: list[dict[str, Any]] = Field(default_factory=list)
    duration_ms: int = 0
    executed_at: datetime
```

---

## 10. Shared Data Contracts: TypeScript Interfaces

*(Contract specification for Aditya's React frontend — place in `frontend/src/types/contracts.ts` during implementation.)*

```typescript
export type UUID = string;
export type ISODateTime = string;

export type TaskStatus =
  | "PENDING"
  | "QUEUED"
  | "PLANNING"
  | "ARCHITECTING"
  | "DEVELOPING"
  | "EXECUTING"
  | "TESTING"
  | "DEBUGGING"
  | "REVIEWING"
  | "AWAITING_APPROVAL"
  | "COMPLETED"
  | "FAILED"
  | "CANCELLED";

export type AgentName =
  | "planner"
  | "architect"
  | "developer"
  | "tester"
  | "debugger"
  | "reviewer";

export type AgentRunStatus = "RUNNING" | "COMPLETED" | "FAILED" | "CANCELLED";

export type ApprovalStatus = "PENDING" | "APPROVED" | "REJECTED" | "CANCELLED";

export type ToolName =
  | "create_file"
  | "read_file"
  | "update_file"
  | "list_files"
  | "delete_file"
  | "execute_command"
  | "run_tests"
  | "get_execution_logs";

export type EventType =
  | "task.created"
  | "task.status_changed"
  | "agent.started"
  | "agent.completed"
  | "agent.failed"
  | "llm.request_started"
  | "llm.response_received"
  | "tool.started"
  | "tool.completed"
  | "tool.failed"
  | "approval.requested"
  | "approval.resolved"
  | "execution.stdout"
  | "execution.stderr"
  | "test.started"
  | "test.completed"
  | "task.completed"
  | "task.failed"
  | "task.cancelled";

// --- Standard API Envelopes ---

export interface ErrorDetail {
  code: string;
  message: string;
  details?: unknown;
}

export interface ApiSuccessResponse<T> {
  success: true;
  data: T;
  message: string;
}

export interface ApiErrorResponse {
  success: false;
  error: ErrorDetail;
}

export type ApiResponse<T> = ApiSuccessResponse<T> | ApiErrorResponse;

// --- Auth ---

export interface User {
  id: UUID;
  email: string;
  created_at: ISODateTime;
}

export interface AuthTokenData {
  user: User;
  access_token: string;
  token_type: "bearer";
}

// --- Projects & Files ---

export interface Project {
  id: UUID;
  user_id: UUID;
  name: string;
  description: string | null;
  workspace_id: string;
  created_at: ISODateTime;
}

export interface CreateProjectRequest {
  name: string;
  description?: string | null;
}

export interface UpdateProjectRequest {
  name?: string;
  description?: string | null;
}

export interface PaginatedList<T> {
  items: T[];
  total: number;
  limit: number;
  offset: number;
}

export interface FileEntry {
  path: string;
  name: string;
  type: "file" | "directory";
  size_bytes: number | null;
}

export interface ProjectFilesData {
  project_id: UUID;
  root_path: string;
  entries: FileEntry[];
}

export interface FileContentData {
  project_id: UUID;
  path: string;
  content: string;
  size_bytes: number;
  encoding: string;
}

// --- Tasks, Agents, Logs, Tests & Artifacts ---

export interface CreateTaskRequest {
  requirement: string;
  model_preference?: string | null;
}

export interface ApprovalRequest {
  id: UUID;
  task_id: UUID;
  agent_run_id: UUID;
  tool_call_id: UUID;
  action_type: string;
  summary: string;
  arguments: Record<string, unknown>;
  status: ApprovalStatus;
  comment: string | null;
  created_at: ISODateTime;
  resolved_at: ISODateTime | null;
}

export interface ApprovalDecisionRequest {
  decision: "approved" | "rejected";
  comment?: string | null;
}

export interface ApprovalDecisionResponse {
  id: UUID;
  task_id: UUID;
  status: ApprovalStatus;
  comment: string | null;
  task_status: TaskStatus;
  resolved_at: ISODateTime;
}

export interface Task {
  task_id: UUID;
  project_id: UUID;
  status: TaskStatus;
  requirement: string;
  model_preference: string | null;
  retry_count: number;
  debug_cycle_count: number;
  error_message: string | null;
  created_at: ISODateTime;
  updated_at: ISODateTime;
}

export interface AgentRun {
  id: UUID;
  task_id: UUID;
  agent_name: AgentName;
  status: AgentRunStatus;
  model_used: string | null;
  output: Record<string, unknown> | null;
  error: string | null;
  started_at: ISODateTime;
  completed_at: ISODateTime | null;
}

export interface ExecutionLogEntry {
  execution_id: UUID;
  tool_name: "execute_command" | "run_tests";
  command: string;
  status: "RUNNING" | "SUCCESS" | "FAILED" | "DENIED";
  exit_code: number | null;
  stdout: string;
  stderr: string;
  duration_ms: number | null;
  started_at: ISODateTime;
}

export interface TestFailureDetail {
  test_name: string;
  file_path?: string;
  error_message: string;
}

export interface TestRunSummary {
  execution_id: UUID;
  framework: string;
  status: "PASSED" | "FAILED" | "ERROR";
  counts_known: boolean;
  passed: number | null;
  failed: number | null;
  skipped: number | null;
  total: number | null;
  duration_ms: number;
  stdout: string;
  stderr: string;
  failures: TestFailureDetail[];
  executed_at: ISODateTime;
}

export type ArtifactType =
  | "source_file"
  | "test_file"
  | "config"
  | "documentation"
  | "archive"
  | "report";

export interface Artifact {
  id: UUID;
  task_id: UUID;
  file_path: string;
  artifact_type: ArtifactType;
  size_bytes: number;
  download_url: string;
  created_at: ISODateTime;
}

// --- WebSocket Event Envelope ---

export interface TaskEvent<TData = Record<string, unknown>> {
  event_id: UUID;
  task_id: UUID;
  sequence: number;
  type: EventType;
  timestamp: ISODateTime;
  data: TData;
}
```

---

## 11. Independent Module Development & Mock Boundaries

Each developer can implement and unit-test their module independently using these frozen boundaries:

1. **Kartik (AI Agent Engine):**
   - **Depends on:** `TaskRepository` / `EventPublisher` interfaces (Aman) and `ToolRegistry.invoke()` (Amrit).
   - **Mocks during parallel dev:** In-memory mock `EventPublisher` + mock `ToolRegistry` returning deterministic `ToolResponse` fixtures.
   - **Delivers:** `Orchestrator.run_task(task_id)`, 6 agent classes implementing `BaseAgent`, and `LLMGateway.generate()`.

2. **Aman (Backend API & Database):**
   - **Depends on:** `Orchestrator.run_task(task_id)` (Kartik) and `WorkspaceManager` / `FilesystemManager` (Amrit).
   - **Mocks during parallel dev:** Stub `run_task()` that emits sample `task.status_changed` and `task.completed` events; local temp-dir stub for `WorkspaceManager`.
   - **Delivers:** SQLAlchemy models, repositories, auth, REST endpoints (`/api/v1/*`), WebSocket manager (`/ws/tasks/{task_id}`), and worker loop.

3. **Aditya (React Frontend):**
   - **Depends on:** REST API JSON contracts and WebSocket event stream (Aman).
   - **Mocks during parallel dev:** Static JSON fixtures or MSW (Mock Service Worker) matching Section 5 & Section 6 envelopes and Section 10 TypeScript interfaces.
   - **Delivers:** Auth pages, Project dashboard, Task creation & live activity timeline, Code/file explorer, Logs/test viewer, Artifact downloader.

4. **Amrit (Docker Execution Engine):**
   - **Depends on:** `ToolRequest`/`ToolResponse` and `ExecutionRequest`/`ExecutionResult` schemas (shared with Kartik & Aman).
   - **Mocks during parallel dev:** Standalone pytest suite calling `WorkspaceManager`, `FilesystemManager`, `CommandExecutor`, `TestRunner`, and `ToolRegistry.invoke()` directly with sample `ToolRequest` objects.
   - **Delivers:** Docker container lifecycle, workspace isolation, path/command security validation, 8 tool implementations, and `.zip` artifact packager.

---

## 12. Environment Variables & CORS Configuration

All four modules read runtime settings from standardized environment variables (loaded by `backend/config.py` and Vite's `VITE_*` prefix for `frontend/`).

### 12.1 Backend Environment Variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `APP_ENV` | No | `development` | Environment name (`development`, `production`, `test`) |
| `HOST` | No | `0.0.0.0` | FastAPI bind host |
| `PORT` | No | `8000` | FastAPI bind port |
| `DATABASE_URL` | No | `sqlite:///./deepslate.db` | SQLite SQLAlchemy connection URL |
| `JWT_SECRET_KEY` | Yes | *(none)* | Secret key for HS256 JWT signing (min 32 chars) |
| `JWT_ALGORITHM` | No | `HS256` | JWT signing algorithm |
| `JWT_EXPIRE_MINUTES` | No | `1440` | Access token lifetime in minutes (24h) |
| `CORS_ORIGINS` | No | `http://localhost:5173` | Comma-separated allowed frontend origins |
| `WORKSPACES_DIR` | No | `./workspaces` | Host directory holding per-project workspaces |
| `DOCKER_SANDBOX_IMAGE` | No | `deepslate-sandbox:latest` | Prebuilt offline execution Docker image |
| `EXECUTION_TIMEOUT_SECONDS` | No | `120` | Default per-command container timeout (max `300`) |
| `MAX_OPERATION_RETRIES` | No | `3` | Max retries for transient LLM/structured-output errors |
| `MAX_DEBUG_CYCLES` | No | `3` | Max `TESTING -> DEBUGGING -> DEVELOPING` loops |
| `GEMINI_API_KEY` | Conditional | *(none)* | Google Gemini API key |
| `GROQ_API_KEY` | Conditional | *(none)* | Groq API key |
| `OLLAMA_BASE_URL` | No | `http://localhost:11434` | Local Ollama endpoint |

### 12.2 Frontend Environment Variables

| Variable | Default | Description |
|---|---|---|
| `VITE_API_BASE_URL` | `http://localhost:8000/api/v1` | Backend REST base URL |
| `VITE_WS_BASE_URL` | `ws://localhost:8000` | Backend WebSocket origin |

### 12.3 CORS Policy

- FastAPI configures `CORSMiddleware` from `CORS_ORIGINS` (split by `,`, trimmed).
- Wildcard `*` is prohibited when `allow_credentials=True`.
- Allowed methods: `GET`, `POST`, `PATCH`, `DELETE`, `OPTIONS`.
- Allowed headers: `Authorization`, `Content-Type`.

---

## 13. Resolved Architectural Decisions Summary

All initial MVP architectural ambiguities are resolved and binding across [ARCHITECTURE.md](./ARCHITECTURE.md) and this specification:

1. **JWT Auth Mandatory from Phase 1:** `/api/v1/auth/{register,login,me}` and `?token=<jwt>` on `/ws/tasks/{task_id}` are enforced from Phase 1 with no `AUTH_DISABLED` bypass.
2. **Single Task Creation/Queueing Endpoint:** `POST /api/v1/projects/{project_id}/tasks` creates and queues tasks directly (`QUEUED`); `POST /api/v1/tasks/{task_id}/execute` has been removed; failed tasks are retried via `POST /api/v1/tasks/{task_id}/retry`.
3. **Explicit Approval Gates:** `AWAITING_APPROVAL` status, dedicated `approvals` table, `GET /api/v1/tasks/{task_id}/approvals`, `POST /api/v1/tasks/{task_id}/approvals/{approval_id}`, and `approval.requested` / `approval.resolved` WebSocket events.
4. **In-Process `asyncio` Worker:** Runs inside FastAPI `lifespan`, polling SQLite `QUEUED` tasks and running blocking Docker operations via `asyncio.to_thread`.
5. **Restart Recovery:** Interrupted active tasks (`PLANNING`..`REVIEWING`, `EXECUTING`, `AWAITING_APPROVAL`) are marked `FAILED` on server startup with `checkpoint_data` preserved for explicit user retry.
6. **Offline Prebuilt Execution Containers:** Containers use prebuilt `DOCKER_SANDBOX_IMAGE` with dependencies baked in and `network_mode="none"` enforced.
7. **Logs & Tests Storage:** Stored in existing `tool_calls`, `task_events`, and `agent_runs` tables without adding `executions` or `test_runs` tables.
8. **LLM Structured Output:** LiteLLM transport wrapped by provider-specific structured output adapters with Pydantic validation and controlled retries (up to 3 attempts).
9. **Standardized Env & CORS:** Standardized backend/frontend `.env` variable names and strict `CORS_ORIGINS` configuration.
