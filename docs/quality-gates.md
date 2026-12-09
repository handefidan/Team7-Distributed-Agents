# Output Quality Gates Specification (Sprint 5)

To guarantee that downstream dependent tasks and exported deliverables never receive empty, truncated, or malformed outputs from worker LLMs, `shared/quality.py` enforces three deterministic output quality gates before a task is marked `completed`.

## Validation Categories

| Category | Trigger Condition | Example Failure | Recovery Action |
| :--- | :--- | :--- | :--- |
| **`empty_output`** | Output is `None`, empty `""`, or whitespace-only. | `""` or `"\n   "` | Worker marks task `failed` (`model returned empty output`); Master retries on next idle agent. |
| **`too_short`** | Stripped output length is below the task type's minimum character threshold (`DEFAULT_MIN_OUTPUT_LENGTH`). | `"def f(): pass"` (13 chars < 30 chars for `backend`) | Worker marks task `failed` (`output quality check failed (too_short)`); Master records `agent_failed` and reassigns task to another qualifying agent. |
| **`wrong_type`** | Output format does not match the expected artifact type for `TaskType`. | Prose explanation without code/file markers for `backend`; HTML 502 page for `database`; plain text without Markdown structure for `documentation`; invalid JSON for `review`. | Worker marks task `failed` (`output quality check failed (wrong_type)`); Master records `agent_failed`, excludes the failing agent and retries on the next agent. |

## Minimum Length Thresholds by `TaskType`

| `TaskType` | Minimum Length (chars) | Expected Format Rules |
| :--- | :---: | :--- |
| `requirements` | 40 | Structured specification text (no raw JSON error objects). |
| `frontend` | 30 | Recognizable code syntax or `=== FILE: frontend/... ===` marker. |
| `backend` | 30 | Recognizable code syntax or `=== FILE: backend/... ===` marker (no HTML error pages). |
| `database` | 25 | SQL statements (`CREATE TABLE`, `SELECT`, etc.) or `=== FILE: sql/... ===` marker. |
| `testing` | 30 | Test code (`def test_`, `assert`, etc.) or `=== FILE: tests/... ===` marker. |
| `integration` | 30 | Integration code/config or `=== FILE: integration/... ===` marker. |
| `documentation` | 50 | Markdown headings (`#`), lists (`-`/`*`), fenced code blocks, or `=== FILE: README.md ===`. |
| `review` | 15 | Valid JSON object conforming to `ReviewOutput` (`{"decision": "approved"|"rejected", "reason": "..."}`). |

## Configuration
- **Worker Agent (`agent/main.py`):** Enabled by default via `AGENT_STRICT_QUALITY=true` (can be disabled with `AGENT_STRICT_QUALITY=false` for raw model debugging).
- **Master Orchestrator (`master/orchestrator.py`):** Accepts an optional `quality_check: QualityFn | None` in `run_plan()` / `run_task()`, which records failed checks as `quality_rejected` in `Attempt.outcome` and triggers standard error recovery. The master API (`POST /api/v1/plan/run`) does not pass one, so in normal runs the gates run on the worker and a failed check appears as `agent_failed` (see Scenario 2 in `docs/measurement-results.md`).
