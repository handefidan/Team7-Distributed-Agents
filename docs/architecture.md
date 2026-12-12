# Architecture Document

**Project:** Distributed AI Software Development Platform (CM6453 Software Processes, Team 7)
**Version:** 1.2 (Sprint 5, final system; sections 2–3 updated in the Sprint 5 code and documentation review) · **Author:** Nehir Tunç

## 1. Overview

A user enters a software requirement. A **master agent** splits it into subtasks with a local LLM, and sends tasks to **worker agents**. Each worker agent runs on its own computer and uses its own local model through Ollama (for example `llama3` or `qwen2.5-coder:1.5b`). No cloud API key is needed. The master and the agents talk over HTTP and JSON.

![Final architecture diagram](architecture-final.png)

*Final architecture at the end of Sprint 5. Editable source: [`architecture-final.svg`](architecture-final.svg). The earlier [Sprint 1–2 diagram](architecture.png) is kept for the sprint history.*

## 2. Components

| Component | Location in the repository | What it does |
|---|---|---|
| Dashboard (web interface) | `frontend/index.html` | Served by the master at `/`. Requirement input, plan and task status, agent health, connect/join, logs, timing metrics, live preview, ZIP and GitHub export. |
| Master API | `master/main.py` | FastAPI app on port 8000. Registers agents, decomposes requirements, dispatches tasks, runs whole plans, serves the dashboard, reports and exports. |
| Decomposition | `master/decompose.py` | Splits the requirement into typed subtasks with dependencies using the master's local Ollama model; falls back to a fixed five-task plan when the model is not available. |
| Classification & selection | `master/classify.py`, `master/selection.py` | Turns a task type into minimum scores (main ≥ 65, second ≥ 55) and, among the idle agents that meet them, picks the one strongest on the capabilities the task needs (weighted score; then total score, then `agent_id`). |
| Dependency management | `master/dependency.py` | Maps `T1`, `T2` … to UUIDs, rejects cycles, keeps tasks blocked until their prerequisites are completed and passes their outputs on. Records per-task timing metrics. |
| Orchestrator | `master/orchestrator.py` | Runs the plan: sends ready tasks in parallel, collects results, asks the Review Agent, and applies the recovery rules (`docs/error-recovery.md`). |
| Integration & export | `master/exporter.py` | Collects the files written by the agents into one project folder tree, ZIP, live preview and GitHub publish. |
| Reporting | `master/reporting.py` | Agent/model comparison: quality (success rate, attempts) against speed. |
| Worker agent | `agent/main.py` | One per computer (port 8001 and up). Acknowledges a task at once, runs it on its own Ollama model in the background, checks output quality, and reports health and result. Run with `AGENT_SUPPORTED_TYPES=review` it is the Review Agent. |
| Shared code | `shared/schemas.py`, `shared/network.py`, `shared/quality.py` | Message formats (API contract), Tailscale address binding, output quality gates. |
| Legacy Sprint 1 API | `backend/` | First prototype, replaced by the master API. `backend/agents.json` is still the master's default agent list. |
| Tests and CI | `tests/`, `.github/workflows/ci.yml` | pytest suite (see `docs/feature-test-matrix.md`) run on every push and pull request. |

If the local model is not available, decomposition falls back to a fixed five-task breakdown, so the endpoint still works offline and in tests.

## 3. Main flow

1. The user types a requirement in the dashboard.
2. The master decomposes it (`POST /api/v1/requirements/decompose_and_map`): subtasks with a type, dependencies and required scores, mapped to UUIDs.
3. Worker agents are registered (`POST /api/v1/agents`, the dashboard's **Connect** button, or the worker registers itself with `MASTER_URL`).
4. The user starts the run (`POST /api/v1/plan/run`). For every ready task the master picks the best idle qualifying agent and sends it the task with its prerequisites' outputs in `context`.
5. The agent acknowledges at once and runs the task on its Ollama model; the master polls `GET /agent/v1/tasks/{task_id}/result`.
6. A completed output is checked by a Review Agent when one is available. A failure or rejection sends the task to the next suitable agent (up to 3 attempts); tasks after a failed task stay blocked.
7. Completed outputs unblock the next tasks. At the end, the generated files are integrated into one project (preview, ZIP, GitHub), the dashboard shows status and timing metrics, and `GET /api/v1/reports/agents` gives the agent/model comparison.

## 4. Data

**Subtask:** `task_id`, `title`, `category` (frontend, backend, database, testing, documentation, integration, requirements), `description`, `dependencies`.

**Agent:** `agent_id`, `name` or `base_url`, `model`, capability scores `coding`, `reasoning`, `context` (0 to 100).

**Task message and acknowledgement:** defined in `shared/schemas.py` and described in `docs/api/task-dispatch-contract.md`.

## 5. Design decisions

| Decision | Reason |
|---|---|
| Local models with Ollama | Free, no API key, works on every member's computer. |
| FastAPI | Small, fast to build, and gives a test page (Swagger, `/docs`) for the demo. |
| One agent service per computer | Matches the course idea: each computer has its own LLM and strengths. |
| Fallback decomposition | The master keeps working when the model is down. |
| Pydantic schemas shared by master and agents | The message format is the same in code and in the documentation. |

## 6. Conflict resolution

Several agents work on one project at the same time, so the master prevents or resolves these conflicts:

| Conflict | How it is resolved | Where |
|---|---|---|
| Two ready tasks pick the same idle agent at the same moment | Agent selection and sending run under one lock (`dispatch_lock`), so only one task gets the idle agent; the other picks the next one or waits | `master/main.py` (`select_and_dispatch`, `review_output`) |
| A task would start before the work it builds on exists | Dependency guard: a task is sent only when all its prerequisites are `completed`; their outputs are passed in `context` so agents build on each other's results instead of contradicting them | `master/dependency.py` |
| Contradictory or circular task order from the model | Dependency cycles are rejected with `422`; unknown dependency labels are ignored and logged | `master/dependency.py` |
| Two agents disagree on a result (a reviewer rejects a worker's output) | The output is not accepted; the task moves to another agent within the 3-attempt limit | `master/orchestrator.py`, `docs/error-recovery.md` |
| Two agents write a file with the same path | When the outputs are integrated, the later file is renamed (`app.py` → `app_2.py`) so nothing is overwritten; every file is placed in its domain folder (`backend/`, `frontend/`, `sql/`, `tests/`, `docs/`, …) and aliases such as `db/` are normalised | `master/exporter.py` (`extract_project_files`) |
| Several README files | An agent-written `README.md` is kept and the project structure is appended; otherwise one is generated listing which agent wrote which files | `master/exporter.py` |

