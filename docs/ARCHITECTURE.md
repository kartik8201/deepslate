# **DEEPSLATE — Initial Technical Specification**

Architecture v1.0

Hackathon MVP

28 November 2026

**Document purpose:** Establish the technical architecture, module boundaries, communication contracts, database design, implementation sequence, and integration responsibilities for DEEPSLATE.

**Status:** Initial engineering specification. This document is the single source of truth for all four developers.

## **1. System overview**

### **1.1 Product definition**

DEEPSLATE is an autonomous AI software engineering platform that transforms natural-language software requirements into executable, tested software projects.

A user submits a software requirement. DEEPSLATE coordinates specialized AI agents to:

1. Understand and analyze requirements.
2. Plan the implementation.
3. Design the software architecture.
4. Generate application code.
5. Execute code in an isolated environment.
6. Run tests and identify failures.
7. Debug and improve the implementation.
8. Deliver the generated project and execution results.

The platform operates through a controlled agent orchestration system rather than allowing individual LLMs to independently execute arbitrary operations.

### **1.2 Core architectural decisions**

| Area                 | Decision                                      |
| -------------------- | --------------------------------------------- |
| Backend              | FastAPI                                       |
| Frontend             | React + Vite                                  |
| Styling              | Tailwind CSS                                  |
| Database             | SQLite                                        |
| ORM                  | SQLAlchemy                                    |
| Validation           | Pydantic                                      |
| Authentication       | Mandatory JWT Bearer auth from Phase 1        |
| Agent orchestration  | Custom Python state machine                   |
| LLM integration      | LiteLLM + provider structured output adapters |
| Cloud models         | Gemini, Groq                                  |
| Local models         | Ollama / Qwen                                 |
| Execution            | Docker (prebuilt images, `network_mode="none"`) |
| Communication        | REST + WebSockets                             |
| Background execution | Persistent SQLite queue + in-process asyncio worker |
| Version control      | Git                                           |
| Initial deployment   | Single server                                 |

**Important architectural decision:** Do not introduce LangChain, CrewAI, AutoGen, Redis, Kubernetes, or microservices for the initial MVP.

A lightweight custom orchestrator provides sufficient control and makes debugging significantly easier.

## **2. Complete system architecture**

### **2.1 High-level architecture**

[Engineer Python projects like a PRO: Structure & Tools](https://images.openai.com/static-rsc-4/vxP7biW47IzE9zfgtD-6UXvdloK3jfDsyPIiNT67_e5udAcpV8sstZDjtzbj9B6SHVf5Kan-Z-lBTdPwm3oOBYLeN6QH0o-U96bnSkTvcV_0_q_PDuShjiCC3gmL-J8HmzJlnqlPgGJa07tYZ5zMKBEz3ioLmDsT2iqgqyRZNdI?purpose=inline)

[decodingai.com](https://www.decodingai.com/p/engineer-python-projects-like-a-pro?utm_source=chatgpt.com)

The system consists of two independent logical planes.

**Control plane:** Responsible for understanding requests, orchestrating agents, managing state, interacting with LLM providers, and controlling execution.

**Execution plane:** Responsible for filesystem operations, command execution, dependency installation, application execution, and testing inside Docker containers.

### **2.2 Architecture diagram**

Invalid or unsupported diagram

```

flowchart TB
    U[User] --> FE[React Frontend]

    FE -->|REST API| API[FastAPI Backend]
    FE <-->|WebSocket| WS[WebSocket Manager]

    subgraph CP[CONTROL PLANE]
        API --> AUTH[Authentication and Permissions]
        API --> DB[(SQLite Database)]
        API --> ORCH[Agent Orchestrator]
        ORCH --> STATE[Task State Manager]
        ORCH --> GATEWAY[LLM Gateway]
        GATEWAY --> GEM[Gemini]
        GATEWAY --> GROQ[Groq]
        GATEWAY --> OLLAMA[Ollama / Qwen]
        ORCH --> TOOLS[Tool Registry]
        TOOLS --> POLICY[Permission Validator]
        STATE --> DB
        ORCH --> EVENTS[Event Manager]
        EVENTS --> DB
        EVENTS --> WS
    end

    subgraph EP[EXECUTION PLANE]
        TOOLS --> WORKER[Execution Worker]
        WORKER --> DOCKER[Docker Manager]
        DOCKER --> BOX[Isolated Container]
        BOX --> FS[Project Filesystem]
        BOX --> TEST[Test Runner]
        BOX --> LOGS[Execution Logs]
    end

    WS --> FE

```

### **2.3 Control plane components**

| Component            | Responsibility                               |
| -------------------- | -------------------------------------------- |
| API Gateway          | Accept requests and validate inputs          |
| Authentication       | Identify users and verify access             |
| Agent Orchestrator   | Control agent execution and transitions      |
| Task State Manager   | Maintain persistent task state               |
| LLM Gateway          | Route requests to available models           |
| Tool Registry        | Expose approved operations to agents         |
| Permission Validator | Authorize every tool invocation              |
| Event Manager        | Persist and distribute execution events      |
| Database             | Store projects, tasks, messages, and results |
| WebSocket Manager    | Stream task activity to frontend             |

### **2.4 Execution plane components**

| Component          | Responsibility                         |
| ------------------ | -------------------------------------- |
| Execution Worker   | Process queued execution requests      |
| Docker Manager     | Create, manage, and destroy containers |
| Filesystem Manager | Read and write project files           |
| Command Executor   | Execute approved commands              |
| Test Runner        | Run project tests                      |
| Log Collector      | Capture stdout, stderr, and exit codes |
| Artifact Manager   | Package and expose generated projects  |

**Boundary rule:** The control plane requests operations. The execution plane performs them. The LLM never receives direct access to the Docker daemon, host filesystem, or unrestricted shell.

## **3. Component responsibilities and ownership**

### **3.1 Team ownership**

**Kartik — AI orchestration**

AI / Runtime

- Agent orchestrator and state machine.
- Agent definitions and prompt management.
- LLM gateway abstraction.
- Gemini, Groq and Ollama integration.
- Model selection and fallback.
- Agent-to-tool protocol.

  **Aman — Backend**

  API / Database
- FastAPI application.
- REST API endpoints.
- SQLAlchemy models and migrations.
- Database operations.
- Task and project persistence.
- WebSocket backend integration.

  **Aditya — Frontend**

  React / UI
- React application and dashboard.
- Project creation interface.
- Task execution interface.
- Live agent activity display.
- Code and file explorer.
- Logs, test results and status indicators.

  **Amrit — Execution**

  Docker / Testing
- Docker container lifecycle.
- Isolated workspace management.
- Filesystem operations.
- Command execution.
- Test execution.
- Output collection and artifact packaging.

### **3.2 Module ownership and interfaces**

| Module           | Owner          | Public interface               |
| ---------------- | -------------- | ------------------------------ |
| `backend/services/` (orchestrator & worker) | Kartik + Aman | `run_task(task_id)`, in-process asyncio worker |
| `backend/agents/` | Kartik        | `execute(context)`             |
| `backend/llm/`   | Kartik         | `generate(request)`            |
| `backend/tools/` | Kartik + Amrit | `invoke(tool_request)`         |
| `backend/api/`   | Aman           | REST endpoints + WebSocket routes |
| `backend/database/` | Aman        | SQLAlchemy models/repositories |
| `backend/services/` (events & WS) | Aman | `publish_event(event)`     |
| `frontend/`      | Aditya         | REST and WebSocket clients     |
| `docker/`        | Amrit          | Sandbox image, `execute(command_request)`, filesystem, `run_tests(workspace_id)` |

These interfaces must be agreed upon before parallel development begins.

## **4. Agent orchestration design**

### **4.1 Agent architecture**

DEEPSLATE uses specialized logical agents coordinated by one central orchestrator.

Agents are not independent services. They are Python modules sharing a common execution context and using the same LLM gateway.

This avoids unnecessary inter-agent networking and simplifies state management.

### **4.2 Initial agent definitions**

| Agent     | Responsibility                                            | Output                     |
| --------- | --------------------------------------------------------- | -------------------------- |
| Planner   | Analyze user requirements and divide work into tasks      | Implementation plan        |
| Architect | Define application structure, technologies and interfaces | Architecture specification |
| Developer | Generate and modify source files                          | File operations            |
| Tester    | Run tests and evaluate results                            | Test report                |
| Debugger  | Analyze failures and propose fixes                        | Code modifications         |
| Reviewer  | Evaluate implementation completeness                      | Final review               |

The Reviewer is optional for the first MVP milestone.

### **4.3 Agent execution workflow**

Invalid or unsupported diagram

```

flowchart TD
    A[User Requirement] --> B[Create Persistent Task]
    B --> C[Planner Agent]
    C --> D[Architecture Agent]
    D --> E[Implementation Plan]
    E --> F[Developer Agent]
    F --> G[Execute in Docker]
    G --> H[Tester Agent]
    H --> I{Tests Passed?}
    I -->|No| J[Debugger Agent]
    J --> F
    I -->|Yes| K[Reviewer Agent]
    K --> L{Approved?}
    L -->|No| F
    L -->|Yes| M[Package Project]
    M --> N[Task Completed]

```

### **4.4 Orchestrator state machine**

Every task must follow an explicitly defined state machine.

| State               | Meaning                                        |
| ------------------- | ---------------------------------------------- |
| `PENDING`           | Task created (transient pre-queue state)       |
| `QUEUED`            | Waiting for in-process asyncio worker          |
| `PLANNING`          | Requirements being analyzed                    |
| `ARCHITECTING`      | Architecture being generated                   |
| `DEVELOPING`        | Source code being generated                    |
| `EXECUTING`         | Commands running                               |
| `TESTING`           | Tests being executed                           |
| `DEBUGGING`         | Failures being investigated                    |
| `REVIEWING`         | Implementation being evaluated                 |
| `AWAITING_APPROVAL` | Paused awaiting explicit user approval decision |
| `COMPLETED`         | Successfully delivered                         |
| `FAILED`            | Unrecoverable error or interrupted by restart  |
| `CANCELLED`         | User cancelled execution                       |

A task must never jump between states without a recorded transition.

### **4.5 Orchestration rules**

1. Only the orchestrator (and API for initial queueing, cancellation, approval resolution, or explicit retry) decides task state transitions.
2. Agents receive a structured context, not unrestricted access to the database.
3. Every agent invocation has a unique ID.
4. Every LLM response is recorded.
5. Every tool call is validated before execution; sensitive operations transition the task to `AWAITING_APPROVAL` until resolved through the backend API.
6. Agent outputs must conform to predefined Pydantic schemas via provider-specific structured output adapters.
7. Failed operations must be recorded.
8. Retry attempts must be bounded.
9. Interrupted active tasks (`PLANNING`..`REVIEWING`, `EXECUTING`, `AWAITING_APPROVAL`) are marked `FAILED` on server restart, while preserving their last persisted checkpoint for explicit user retry via `POST /tasks/{task_id}/retry`.
10. Every state transition generates a persistent event.

**Retry policy:** Maximum three attempts per recoverable operation. Maximum three debugging cycles for the initial MVP. Exhausted retries transition the task to `FAILED`.

### **4.6 Shared agent context**

All agents receive a common context structure containing:

- `task_id`
- `project_id`
- `user_requirement`
- `current_state`
- `architecture`
- `implementation_plan`
- `workspace_id`
- `previous_agent_outputs`
- `execution_history`
- `available_tools`
- `constraints`

Agents may append outputs to the context, but only the orchestrator controls task transitions.

## **5. LLM provider integration**

### **5.1 Model gateway architecture**

All model providers must be accessed through one unified interface.

Agents must never communicate directly with Gemini, Groq, or Ollama SDKs.

Invalid or unsupported diagram

```

flowchart TD
    A[Agent] --> B[Model Gateway]
    B --> C[Model Router]
    C --> D[Provider Adapter]
    D --> E[Gemini API]
    D --> F[Groq API]
    D --> G[Ollama API]
    E --> H[Normalized Response]
    F --> H
    G --> H
    H --> B
    B --> A

```

### **5.2 Provider configuration**

| Provider | Purpose                                   | Integration     |
| -------- | ----------------------------------------- | --------------- |
| Gemini   | Planning, architecture, complex reasoning | Gemini API      |
| Groq     | Fast inference and coding tasks           | Groq API        |
| Ollama   | Local inference                           | Ollama HTTP API |
| Qwen     | Local coding model                        | Through Ollama  |

LiteLLM provides base provider connectivity inside the model gateway. Because cloud providers (Gemini, Groq) and local models (Ollama/Qwen) differ in JSON-schema vs. prompt-enforced structured output support, the gateway implements provider-specific structured output adapters with Pydantic validation and controlled retries (up to 3 attempts, feeding validation errors back into repair prompts before falling back across providers). Use LiteLLM's Python integration rather than deploying a separate proxy service initially.

### **5.3 Model routing**

The gateway should support:

- Explicit model selection.
- Default model selection.
- Provider fallback.
- Timeout handling.
- Token usage tracking.
- Error normalization.

Suggested initial routing:

| Agent     | Preferred provider |
| --------- | ------------------ |
| Planner   | Gemini             |
| Architect | Gemini             |
| Developer | Groq / Qwen        |
| Tester    | Groq               |
| Debugger  | Gemini / Groq      |
| Reviewer  | Gemini             |

These are defaults, not hardcoded restrictions. Models must be configurable.

### **5.4 Unified gateway interface**

All agents use:

`generate(request) → response`

Request fields:

| Field             | Type        |
| ----------------- | ----------- |
| `model`           | String      |
| `messages`        | Array       |
| `temperature`     | Float       |
| `max_tokens`      | Integer     |
| `response_format` | JSON / text |
| `timeout`         | Integer     |
| `task_id`         | UUID        |
| `agent_id`        | UUID        |

Response fields:

| Field           | Type          |
| --------------- | ------------- |
| `content`       | String / JSON |
| `provider`      | String        |
| `model`         | String        |
| `usage`         | Object        |
| `latency_ms`    | Integer       |
| `finish_reason` | String        |

API keys, JWT signing secrets, and CORS configuration must be loaded from standardized environment variables. API keys and secrets must never be stored in prompts, logs, or frontend code.

## **6. Database schema**

### **6.1 Database design**

SQLite is sufficient for the initial implementation.

Use SQLAlchemy for persistence and Alembic for schema migrations if time permits.

All IDs should be UUID strings. All timestamps should be stored in UTC.

### **6.2 Core entities**

Invalid or unsupported diagram

```

erDiagram
    USERS ||--o{ PROJECTS : owns
    PROJECTS ||--o{ TASKS : contains
    TASKS ||--o{ AGENT_RUNS : executes
    TASKS ||--o{ TASK_EVENTS : generates
    AGENT_RUNS ||--o{ MESSAGES : produces
    TASKS ||--o{ TOOL_CALLS : invokes
    AGENT_RUNS ||--o{ TOOL_CALLS : executes
    TASKS ||--o{ APPROVALS : requests
    AGENT_RUNS ||--o{ APPROVALS : triggers
    TOOL_CALLS ||--o| APPROVALS : gated_by
    TASKS ||--o{ ARTIFACTS : delivers

    USERS {
        string id PK
        string email
        string password_hash
        datetime created_at
    }
    PROJECTS {
        string id PK
        string user_id FK
        string name
        string description
        string workspace_id
        datetime created_at
    }
    TASKS {
        string id PK
        string project_id FK
        string status
        string requirement
        string model_preference
        int retry_count
        int debug_cycle_count
        string checkpoint_data
        string error_message
        datetime created_at
        datetime updated_at
    }
    AGENT_RUNS {
        string id PK
        string task_id FK
        string agent_name
        string status
        string model_used
        string input
        string output
        string error
        datetime started_at
        datetime completed_at
    }
    MESSAGES {
        string id PK
        string agent_run_id FK
        string role
        string content
        int token_count
        datetime created_at
    }
    TASK_EVENTS {
        string id PK
        string task_id FK
        int sequence
        string event_type
        string payload
        datetime created_at
    }
    TOOL_CALLS {
        string id PK
        string task_id FK
        string agent_run_id FK
        string tool_name
        string arguments
        string reason
        string status
        string result
        string error
        int duration_ms
        datetime created_at
    }
    APPROVALS {
        string id PK
        string task_id FK
        string agent_run_id FK
        string tool_call_id FK
        string action_type
        string summary
        string arguments
        string status
        string comment
        datetime created_at
        datetime resolved_at
    }
    ARTIFACTS {
        string id PK
        string task_id FK
        string file_path
        string artifact_type
        int size_bytes
        datetime created_at
    }

```

### **6.3 Table specifications**

| Table         | Important fields                                               | Purpose                      |
| ------------- | -------------------------------------------------------------- | ---------------------------- |
| `users`       | id, email, password_hash                                       | User accounts                |
| `projects`    | id, user_id, name, workspace_id                                | Project management           |
| `tasks`       | id, project_id, requirement, status, checkpoint_data           | Persistent task lifecycle    |
| `agent_runs`  | id, task_id, agent_name, model_used, input, output, status     | Agent execution history      |
| `messages`    | id, agent_run_id, role, content, token_count                   | LLM conversation history     |
| `task_events` | id, task_id, sequence, event_type, payload                     | Persistent activity timeline |
| `tool_calls`  | id, task_id, agent_run_id, tool_name, arguments, result, status | Tool execution audit         |
| `approvals`   | id, task_id, agent_run_id, tool_call_id, action_type, status   | Human approval requests      |
| `artifacts`   | id, task_id, file_path, artifact_type, size_bytes              | Generated deliverables       |

Execution logs and test results are stored in the existing `tool_calls`, `task_events`, and `agent_runs` tables rather than introducing separate `executions` or `test_runs` tables for the MVP.

### **6.4 Database constraints**

- Foreign keys must be enabled.
- Every task must belong to a project.
- Every agent run must belong to a task.
- Every task event must have a unique sequence number within its task.
- Task status changes must be persisted.
- Tool calls must have execution records, including failures.
- Deleting a project must not accidentally leave orphaned execution resources.
- Use indexes on `project_id`, `task_id`, `status`, and event sequence.

**Critical:** Task events are the source of truth for activity history. The frontend must not manufacture agent activity based on expected workflow stages.

## **7. REST API specifications**

Base URL:

`/api/v1`

All request and response bodies use JSON (except binary artifact downloads). Mandatory JWT Bearer authentication (`Authorization: Bearer <access_token>`) applies from Phase 1 on all endpoints except `/health`, `/auth/register`, and `/auth/login`.

### **7.1 Authentication, health, and project endpoints**

| Method | Endpoint                 | Purpose                      |
| ------ | ------------------------ | ---------------------------- |
| GET    | `/health`                | Service health check         |
| POST   | `/auth/register`         | Register user and issue JWT  |
| POST   | `/auth/login`            | Authenticate user and issue JWT |
| GET    | `/auth/me`               | Get current user profile     |
| POST   | `/projects`              | Create project               |
| GET    | `/projects`              | List projects                |
| GET    | `/projects/{project_id}` | Get project                  |
| PATCH  | `/projects/{project_id}` | Update project               |
| DELETE | `/projects/{project_id}` | Delete project               |

Create project request:

| Field         | Type             |
| ------------- | ---------------- |
| `name`        | String           |
| `description` | String, optional |

### **7.2 Task and approval endpoints**

`POST /projects/{project_id}/tasks` is the single task creation and queueing endpoint; no duplicate `/tasks/{task_id}/execute` endpoint is exposed.

| Method | Endpoint                                         | Purpose                            |
| ------ | ------------------------------------------------ | ---------------------------------- |
| POST   | `/projects/{project_id}/tasks`                   | Create and queue task              |
| GET    | `/projects/{project_id}/tasks`                   | List tasks for a project           |
| GET    | `/tasks/{task_id}`                               | Get task status                    |
| POST   | `/tasks/{task_id}/cancel`                        | Cancel task                        |
| POST   | `/tasks/{task_id}/retry`                         | Retry failed task from checkpoint  |
| GET    | `/tasks/{task_id}/events`                        | Retrieve event history             |
| GET    | `/tasks/{task_id}/agents`                        | Retrieve agent execution history   |
| GET    | `/tasks/{task_id}/approvals`                     | List approval requests             |
| POST   | `/tasks/{task_id}/approvals/{approval_id}`       | Approve or reject sensitive action |
| GET    | `/tasks/{task_id}/artifacts`                     | Retrieve generated artifacts       |
| GET    | `/tasks/{task_id}/artifacts/{artifact_id}/download` | Download artifact file          |

Create task request:

| Field              | Type             |
| ------------------ | ---------------- |
| `requirement`      | String           |
| `model_preference` | String, optional |

Create task response:

| Field               | Type             |
| ------------------- | ---------------- |
| `task_id`           | UUID             |
| `project_id`        | UUID             |
| `status`            | String (`QUEUED`) |
| `requirement`       | String           |
| `model_preference`  | String, optional |
| `retry_count`       | Integer          |
| `debug_cycle_count` | Integer          |
| `error_message`     | String, optional |
| `created_at`        | ISO timestamp    |
| `updated_at`        | ISO timestamp    |

### **7.3 Execution logs, tests, and file endpoints**

| Method | Endpoint                               | Purpose                 |
| ------ | -------------------------------------- | ----------------------- |
| GET    | `/tasks/{task_id}/logs`                | Retrieve execution logs |
| GET    | `/tasks/{task_id}/tests`               | Retrieve test results   |
| GET    | `/projects/{project_id}/files`         | List project files      |
| GET    | `/projects/{project_id}/files/content` | Read a file             |

File modification and command execution should go through the internal tool protocol, not unrestricted public endpoints.

### **7.4 Standard API response**

Success responses should follow a consistent structure:

| Field     | Description            |
| --------- | ---------------------- |
| `success` | Boolean                |
| `data`    | Response payload       |
| `message` | Human-readable message |

Errors should contain:

- `success: false`
- `error.code`
- `error.message`
- `error.details`

Use appropriate HTTP status codes: 400, 401, 403, 404, 409, 422, and 500.

## **8. WebSocket event specifications**

### **8.1 Connection**

Endpoint:

`/ws/tasks/{task_id}?token=<jwt_access_token>`

The frontend connects after receiving a task ID from the REST API.

The backend validates the JWT token and verifies project ownership before allowing subscription.

### **8.2 Event format**

Every event must follow the same envelope:

| Field       | Type          | Description                       |
| ----------- | ------------- | --------------------------------- |
| `event_id`  | UUID          | Unique event                      |
| `task_id`   | UUID          | Associated task                   |
| `sequence`  | Integer       | Monotonically increasing sequence |
| `type`      | String        | Event category                    |
| `timestamp` | ISO timestamp | Event time                        |
| `data`      | Object        | Event payload                     |

### **8.3 Supported event types**

| Event                   | Meaning                    |
| ----------------------- | -------------------------- |
| `task.created`          | Task created               |
| `task.status_changed`   | State transition           |
| `agent.started`         | Agent invocation started   |
| `agent.completed`       | Agent invocation completed |
| `agent.failed`          | Agent invocation failed    |
| `llm.request_started`   | Model request started      |
| `llm.response_received` | Model response received    |
| `tool.started`          | Tool execution started        |
| `tool.completed`        | Tool execution completed      |
| `tool.failed`           | Tool execution failed         |
| `approval.requested`    | Human approval requested      |
| `approval.resolved`     | Human approval granted/denied |
| `execution.stdout`      | Standard output               |
| `execution.stderr`      | Standard error             |
| `test.started`          | Testing started            |
| `test.completed`        | Testing completed          |
| `task.completed`        | Task delivered             |
| `task.failed`           | Task failed                |
| `task.cancelled`        | Task cancelled             |

### **8.4 Activity authenticity**

The activity dashboard must reflect real backend events.

For example:

- An agent becomes active only after its invocation starts.
- A tool appears as running only after execution begins.
- Tests appear completed only after the test runner returns.
- A task appears completed only after artifact verification.

**Persistence rule:** Write events to SQLite before broadcasting them through WebSockets.

If a client disconnects, it must be able to retrieve missed events using the REST events endpoint and resume from its last sequence number.

## **9. Agent-to-tool communication protocol**

### **9.1 Design principle**

LLMs propose actions. The backend validates them. Approved tools perform them.

The LLM must never receive unrestricted shell access.

### **9.2 Tool registry**

The initial registry should expose:

| Tool                 | Purpose                   | Owner |
| -------------------- | ------------------------- | ----- |
| `create_file`        | Create source file        | Amrit |
| `read_file`          | Read source file          | Amrit |
| `update_file`        | Modify source file        | Amrit |
| `list_files`         | Inspect workspace         | Amrit |
| `delete_file`        | Delete permitted file     | Amrit |
| `execute_command`    | Execute approved command  | Amrit |
| `run_tests`          | Execute tests             | Amrit |
| `get_execution_logs` | Retrieve execution output | Amrit |

### **9.3 Tool request contract**

Every invocation must contain:

| Field          | Type   |
| -------------- | ------ |
| `call_id`      | UUID   |
| `task_id`      | UUID   |
| `agent_run_id` | UUID   |
| `tool_name`    | String |
| `arguments`    | Object |
| `reason`       | String |

Example:

```

{
  "call_id": "uuid",
  "task_id": "uuid",
  "agent_run_id": "uuid",
  "tool_name": "create_file",
  "arguments": {
    "path": "src/main.py",
    "content": "..."
  },
  "reason": "Create application entry point"
}

```

### **9.4 Tool response contract**

| Field         | Type                      |
| ------------- | ------------------------- |
| `call_id`     | UUID                      |
| `status`      | success / failed / denied |
| `result`      | Object                    |
| `error`       | Object, optional          |
| `duration_ms` | Integer                   |

### **9.5 Execution pipeline**

Invalid or unsupported diagram

```

flowchart TD
    A[Agent proposes tool call] --> B[Validate schema]
    B --> C[Check task permissions]
    C --> D[Validate workspace path]
    D --> E{Authorized?}
    E -->|No| F[Return denied]
    E -->|Approval Required| G1[Create approval record and transition to AWAITING_APPROVAL]
    G1 --> G2{Approved by user?}
    G2 -->|No| F
    G2 -->|Yes| G[Execute tool]
    E -->|Yes| G[Execute tool]
    G --> H[Capture output]
    H --> I[Persist tool result]
    I --> J[Publish event]
    J --> K[Return result to agent]

```

### **9.6 Filesystem restrictions**

- All paths must resolve inside the assigned workspace.
- Reject `../` traversal and absolute host paths.
- Prevent symlink escapes.
- Limit file sizes.
- Restrict deletion to workspace files.
- Never expose host environment variables.

### **9.7 Command execution restrictions**

Commands must pass an allowlist and policy validation.

Initial permitted commands may include:

- `python`
- `pytest`
- `node`
- `npx` (offline local binaries only)
- `pip` / `npm` restricted to offline cache / pre-installed packages (`--no-index` / `--offline`)

This is not permission to execute arbitrary arguments or arbitrary scripts outside the workspace.

Additional restrictions:

- No host shell access.
- No privileged Docker containers.
- No host filesystem mounts other than explicitly assigned workspace directories.
- No Docker socket access from the container.
- No unrestricted network access (`network_mode="none"` enforced during execution; dependencies are prebuilt in the sandbox Docker image).
- Enforce execution timeouts and resource limits.

Potentially destructive operations and policy exceptions require an explicit backend approval decision (`AWAITING_APPROVAL`).

## **10. Docker execution architecture**

### **10.1 Execution model**

Every project receives an isolated workspace.

Docker containers execute commands against that workspace through a controlled execution service.

Invalid or unsupported diagram

```

flowchart TD
    A[Orchestrator] --> B[Tool Registry]
    B --> C[Execution Worker]
    C --> D[Docker Manager]
    D --> E[Container]
    E --> F[Workspace Mount]
    E --> G[Command Runner]
    G --> H[stdout / stderr]
    H --> I[Log Collector]
    I --> C
    C --> J[Database Events]

```

### **10.2 Container lifecycle**

1. Create or retrieve project workspace.
2. Create container from prebuilt approved DEEPSLATE sandbox image (`DOCKER_SANDBOX_IMAGE`) containing required Python/Node dependencies.
3. Mount only the assigned workspace.
4. Apply CPU, memory, `network_mode="none"`, and execution-time limits.
5. Execute approved commands.
6. Capture stdout, stderr and exit code.
7. Persist execution results.
8. Stop the container when execution finishes.
9. Remove temporary containers.

For the MVP, a container can be reused for sequential commands within one task, provided its state and permissions remain controlled.

### **10.3 Initial resource limits**

These are starting defaults, not final production capacity guarantees.

| Resource          | Initial limit                      |
| ----------------- | ---------------------------------- |
| CPU               | 2 cores                            |
| RAM               | 2 GB                               |
| Execution timeout | 120 seconds                        |
| Workspace         | 500 MB                             |
| Processes         | Restricted                         |
| Privileges        | Non-root                           |
| Network           | Disabled (`network_mode="none"`)   |

### **10.4 Workspace structure**

Each project should have a separate directory:

```
workspaces/
    {project_id}/
        src/
        tests/
        docs/
        generated/
        .deepslate/
```

The `.deepslate` directory contains platform-managed metadata and must not be treated as arbitrary user code.

### **10.5 Execution result**

Every command execution must return:

- Execution ID.
- Command identifier.
- Exit code.
- Standard output.
- Standard error.
- Start time.
- Completion time.
- Execution duration.
- Execution status.

The backend uses this information to update task state and generate real activity events.

## **11. Security and permission model**

### **11.1 Security boundaries**

DEEPSLATE has four security boundaries:

1. User → Backend
2. Backend → LLM Provider
3. Agent → Tool Registry
4. Execution Worker → Docker Container

Each boundary must validate incoming data and enforce permissions.

### **11.2 Permission matrix**

| Operation         | Planner | Architect | Developer  | Tester | Debugger   |
| ----------------- | ------- | --------- | ---------- | ------ | ---------- |
| Read workspace    | Yes     | Yes       | Yes        | Yes    | Yes        |
| Create files      | No      | No        | Yes        | No     | Yes        |
| Modify files      | No      | No        | Yes        | No     | Yes        |
| Delete files      | No      | No        | Restricted | No     | Restricted |
| Execute commands  | No      | No        | Restricted | Yes    | Restricted |
| Run tests         | No      | No        | No         | Yes    | Yes        |
| Change task state | No      | No        | No         | No     | No         |

Only the orchestrator can change task states.

Tool permissions must be checked server-side, regardless of what the agent requests.

### **11.3 Essential security requirements**

- Standardized environment variables for API keys, JWT signing secrets, and CORS allowed origins.
- Mandatory JWT Bearer authentication from Phase 1 (no `AUTH_DISABLED` bypass).
- Passwords hashed using `bcrypt` or `argon2`.
- User authorization checked on every project and task endpoint (including WebSocket subscriptions).
- Workspace isolation between projects.
- Docker containers run as non-root with `network_mode="none"` and prebuilt dependency images.
- No privileged containers.
- No unrestricted shell execution.
- No Docker socket exposure.
- File path traversal prevention.
- Request size and rate limits.
- Execution timeouts.
- Resource quotas.
- Sanitized execution logs.
- Audit records for tool calls and approval decisions.

### **11.4 Human approval**

The initial MVP supports explicit backend approval gates (`AWAITING_APPROVAL` task state, `approvals` table, REST approval endpoints, and `approval.requested` / `approval.resolved` WebSocket events) for:

- Potentially destructive file operations (e.g., deleting non-empty source files or bulk deletes).
- Operations outside the normal workspace policy.
- Additional permissions requested by agents.

Unrestricted network access remains disabled during execution in the MVP via prebuilt Docker images (`network_mode="none"`). Approval must always be granted through the backend API, never inferred from an LLM response.

## **12. Integration dependencies between developers**

Parallel development is possible, but only if interfaces are frozen early.

### **12.1 Dependency graph**

Invalid or unsupported diagram

```

flowchart TD
    A[Kartik: Agent Runtime] --> B[Aman: FastAPI Integration]
    C[Amrit: Docker Execution] --> A
    C --> B
    B --> D[Aditya: Frontend Integration]
    A --> D
    C --> D

```

### **12.2 Integration contract**

| Developer | Must deliver                       | Required from                             |
| --------- | ---------------------------------- | ----------------------------------------- |
| Kartik    | Orchestrator, agents, gateway      | Aman DB interfaces; Amrit tool interfaces |
| Aman      | API, models, WebSockets            | Kartik task/event contracts               |
| Aditya    | Dashboard, task UI, event handling | Aman API and WebSocket contracts          |
| Amrit     | Docker, filesystem, execution      | Kartik tool contracts                     |

### **12.3 Exact integration interfaces**

The following interfaces must be agreed upon:

**Kartik ↔ Aman**

- Task creation and retrieval.
- Agent run creation and completion.
- Task state transitions.
- Persistent event publishing.
- Task recovery after backend restart.

**Kartik ↔ Amrit**

- Tool request schema.
- Tool response schema.
- Filesystem operation contracts.
- Execution timeout handling.
- Execution output format.

**Aman ↔ Aditya**

- REST endpoint definitions.
- JSON response structures.
- Error response structures.
- WebSocket connection format.
- Event naming and payloads.

**Amrit ↔ Aman**

- Workspace identifiers.
- Execution job identifiers.
- Container lifecycle.
- Execution logs.
- Artifact locations.

### **12.4 Integration rule**

Do not independently invent request or response structures.

All shared interfaces must be documented in the repository before implementation.

## **13. Initial repository structure**

The repository layout aligns all four modules around a single modular monolith:

```
DEEPSLATE/
│
├── backend/
│   ├── main.py                  # FastAPI app, CORS, lifespan & in-process asyncio worker
│   ├── config.py                # Standardized env & CORS settings
│   ├── schemas/                 # Shared Pydantic models (from API_CONTRACTS.md)
│   │
│   ├── api/                     # Aman: REST + WebSocket endpoints
│   │   ├── auth.py
│   │   ├── projects.py
│   │   ├── tasks.py
│   │   ├── approvals.py
│   │   ├── files.py
│   │   └── ws.py
│   │
│   ├── database/                # Aman: SQLAlchemy models, session, repositories
│   │   ├── models.py
│   │   ├── database.py
│   │   └── repositories.py
│   │
│   ├── agents/                  # Kartik: Planner, Architect, Developer, Tester, Debugger, Reviewer
│   ├── llm/                     # Kartik: LiteLLM gateway + provider structured output adapters
│   ├── tools/                   # Kartik + Amrit: Tool registry, permission matrix, tool schemas
│   └── services/                # Kartik + Aman: Orchestrator state machine, worker, event manager
│
├── docker/                      # Amrit: Prebuilt sandbox Dockerfiles & Docker execution engine
│   ├── Dockerfile               # Prebuilt sandbox image with Python/Node dependencies
│   ├── docker_manager.py
│   ├── filesystem.py
│   ├── command_executor.py
│   ├── test_runner.py
│   └── log_collector.py
│
├── frontend/                    # Aditya: React + Vite + Tailwind UI
│   ├── src/
│   │   ├── components/
│   │   ├── pages/
│   │   ├── hooks/
│   │   ├── services/
│   │   ├── types/
│   │   ├── contexts/
│   │   └── App.jsx
│   ├── package.json
│   └── vite.config.js
│
├── tests/                       # Cross-module unit and integration tests
├── workspaces/                  # Isolated per-project workspace directories
│
├── docs/
│   ├── ARCHITECTURE.md
│   └── API_CONTRACTS.md
│
├── .env.example
├── .gitignore
├── docker-compose.yml
└── README.md
```

The `docker/` execution modules are imported directly by the backend in-process worker rather than deployed as a separate microservice.

## **14. Phased implementation roadmap**

The objective is to achieve one complete working workflow before adding advanced functionality.



Priority: Critical

&#x20;Phase 1 — Foundation



**Goal:** Establish communication between all modules.

| Developer | Deliverables                                      |
| --------- | ------------------------------------------------- |
| Kartik    | LLM gateway interface and basic agent interface   |
| Aman      | FastAPI setup, database and project/task APIs     |
| Aditya    | React setup, dashboard shell and project creation |
| Amrit     | Docker manager and workspace creation             |

Integration milestone: A user can create a project and submit a task.



Priority: Critical

&#x20;Phase 2 — Core intelligence



**Goal:** Make DEEPSLATE understand and plan requirements.

| Developer | Deliverables                                    |
| --------- | ----------------------------------------------- |
| Kartik    | Planner, Architect and orchestrator             |
| Aman      | Agent run persistence and task state management |
| Aditya    | Task details and agent activity interface       |
| Amrit     | Filesystem read/write tools                     |

Integration milestone: A submitted requirement produces a structured implementation plan.



Priority: Critical

&#x20;Phase 3 — Code generation



**Goal:** Generate actual working project files.

| Developer | Deliverables                                             |
| --------- | -------------------------------------------------------- |
| Kartik    | Developer agent and structured tool calls                |
| Aman      | Tool execution API integration                           |
| Aditya    | File explorer and code display                           |
| Amrit     | File creation, modification and Docker command execution |

Integration milestone: DEEPSLATE generates a project and executes it inside Docker.



Priority: Critical

&#x20;Phase 4 — Testing and debugging



**Goal:** Automatically detect and resolve failures.

| Developer | Deliverables                                     |
| --------- | ------------------------------------------------ |
| Kartik    | Tester and Debugger agents                       |
| Aman      | Test results and execution event persistence     |
| Aditya    | Live logs and test results interface             |
| Amrit     | Test runner, log collection and execution limits |

Integration milestone: DEEPSLATE can detect a failed test, modify code and retry.



Priority: High

&#x20;Phase 5 — Final integration



**Goal:** Deliver a complete user-facing product.

- WebSocket activity streaming.
- Startup sweep marking interrupted active tasks `FAILED` with explicit user retry from preserved checkpoints.
- Model fallback and structured output validation retries.
- Error handling and approval resolution flows.
- Container cleanup.
- Artifact packaging.
- End-to-end testing.
- README and deployment documentation.

Integration milestone: A user can describe an application, watch the agents work, and receive a downloadable working project.

## **15. MVP acceptance criteria**

The initial DEEPSLATE implementation is considered successful when all the following conditions are satisfied.

**Acceptance checklist**

0/12 complete

**Project creation**

Users can create and retrieve projects.

**Task persistence**

Every submitted task has a persistent ID and state.

**Planning**

Planner generates a structured implementation plan.

**Architecture**

Architect generates a usable technical design.

**Code generation**

Developer creates real files in the assigned workspace.

**Docker execution**

Generated code executes inside an isolated container.

**Testing**

Tester runs actual tests and captures their results.

**Debugging**

Debugger can analyze failures and modify code.

**Event streaming**

Frontend displays actual persisted execution events.

**Provider integration**

At least one cloud model and one local model can be used.

**Security**

Agents cannot bypass tool permissions or execute unrestricted host commands.

**Delivery**

Users can retrieve generated project files.

## **16. Final architectural decisions**

The following decisions are binding for the initial MVP unless the entire team agrees to change them.

| Decision               | Final choice                                                     |
| ---------------------- | ---------------------------------------------------------------- |
| Architecture           | Modular monolith                                                 |
| Authentication         | Mandatory JWT Bearer auth from Phase 1                           |
| Agent coordination     | Custom Python orchestrator                                       |
| Agent communication    | Shared context and structured outputs                            |
| Model integration      | LiteLLM + provider structured output adapters + Pydantic retries |
| Database               | SQLite (`approvals` added; logs/tests in existing tables)        |
| Persistence            | SQLAlchemy                                                       |
| Task management        | Persistent database-backed queue (`POST /projects/{id}/tasks`)   |
| Background execution   | In-process `asyncio` worker; interrupted tasks `FAILED` on restart for explicit retry |
| Execution isolation    | Prebuilt Docker images with `network_mode="none"`                |
| Agent tool access      | Validated tool registry + `AWAITING_APPROVAL` human gates        |
| Frontend communication | REST + WebSockets (standardized env & CORS config)               |
| Event history          | Persistent event log                                             |
| Workspace              | Isolated project directories                                     |
| Deployment             | Single-server deployment                                         |

### **16.1 What we are deliberately NOT building**

To prevent scope creep during the hackathon, the following are outside the initial MVP:

- Distributed agent clusters.
- Kubernetes orchestration.
- Multi-tenant enterprise infrastructure.
- Multiple independent backend microservices.
- Custom model training.
- Vector databases and RAG infrastructure.
- Autonomous unrestricted internet browsing.
- Complex multi-agent negotiation.
- Production-grade Git branching and merge automation.
- Multi-container application orchestration.

These can be considered after the core workflow works.

### **16.2 The most important engineering principle**

DEEPSLATE must distinguish between three things:

1. **Thinking:** An LLM produces a proposed plan or action.
2. **Execution:** A validated tool performs an actual operation.
3. **Evidence:** The backend records the result of that operation.

The frontend displays evidence, not simulated thinking or fabricated progress.

This separation is fundamental to building a genuinely autonomous software engineering platform rather than a chatbot that merely claims to have built software.

**Specification status:** Initial architecture established. Implementation code is intentionally excluded.

**Recommended next milestone:** Freeze the shared interfaces, establish the repository structure, and get all four developers working against the same API, event, tool, and database contracts before implementing their individual modules.