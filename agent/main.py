"""Worker agent: receives tasks from the master, acknowledges them, and runs
them against a local Ollama model in the background.

The ack contract (Sprint 2) is unaffected by execution: the agent answers
immediately and runs the task afterwards. Execution status is a preview of
Sprint 3, fetched separately via GET /agent/v1/tasks/{task_id}/result.

Binds to this machine's Tailscale IP (via `tailscale ip -4`, or the
TAILSCALE_IP env var) so the API is only reachable over the tailnet.

Run:
  ollama serve &
  AGENT_ID=agent-a AGENT_MODEL=llama3 python -m agent.main
"""
import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from uuid import UUID

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, status
from pydantic import BaseModel, ValidationError

from shared.quality import validate_task_output
from shared.schemas import (
    AckStatus,
    CapabilityScores,
    ReviewOutput,
    TaskAcknowledgement,
    TaskMessage,
    TaskType,
    infer_capabilities,
)

logger = logging.getLogger("agent")
REVIEW_AGENT_CAPABILITIES = CapabilityScores(coding=75, reasoning=90, context=80)

@dataclass
class AgentSettings:
    agent_id: str = "agent-local"
    model: str = "unknown"
    supported_types: set[TaskType] = field(default_factory=lambda: set(TaskType))
    max_queue: int = 5
    ollama_base_url: str = "http://localhost:11434"
    ollama_timeout_seconds: float = 180.0
    master_url: str | None = None
    agent_port: int = 8001
    strict_output_quality: bool = False

    @classmethod
    def from_env(cls) -> "AgentSettings":
        types = os.getenv("AGENT_SUPPORTED_TYPES")
        strict_env = os.getenv("AGENT_STRICT_QUALITY", "true").lower() in ("true", "1", "yes")
        return cls(
            agent_id=os.getenv("AGENT_ID", cls.agent_id),
            model=os.getenv("AGENT_MODEL", cls.model),
            supported_types={TaskType(t.strip()) for t in types.split(",")} if types else set(TaskType),
            max_queue=int(os.getenv("AGENT_MAX_QUEUE", cls.max_queue)),
            ollama_base_url=os.getenv("OLLAMA_BASE_URL", cls.ollama_base_url),
            ollama_timeout_seconds=float(os.getenv("OLLAMA_TIMEOUT_SECONDS", cls.ollama_timeout_seconds)),
            master_url=os.getenv("MASTER_URL") or None,
            agent_port=int(os.getenv("AGENT_PORT", cls.agent_port)),
            strict_output_quality=strict_env,
        )


class ExecutionStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class TaskResult(BaseModel):
    task_id: UUID
    status: ExecutionStatus
    output: str | None = None
    error: str | None = None


def _build_review_prompt(task: TaskMessage) -> str:
    """Prompt specifically engineered for review tasks to enforce strict JSON output."""
    artifact = task.context.get("artifact") or task.context.get("output") or ""
    return (
        "You are a strict technical Review Agent. Evaluate the following task deliverable.\n"
        f"Task Title: {task.title}\n"
        f"Requirements / Description: {task.description}\n"
        f"Submitted Output to Review:\n{artifact}\n\n"
        "Respond ONLY with a valid JSON object using this exact schema (no markdown, no extra text):\n"
        '{"decision": "approved" or "rejected", "reason": "clear explanation or fix instructions"}'
    )


def _parse_and_validate_review(raw_output: str) -> str:
    """Validate review output; raise ValueError if empty, malformed JSON, or invalid schema."""
    cleaned = raw_output.strip()
    if not cleaned:
        raise ValueError("Review model returned empty output")

    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 3:
            cleaned = "\n".join(lines[1:-1]).strip()

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Review model returned malformed JSON: {exc}") from exc

    try:
        validated = ReviewOutput.model_validate(data)
    except ValidationError as exc:
        raise ValueError(f"Review output failed schema validation: {exc}") from exc

    return validated.model_dump_json()


MAX_DEPENDENCY_CONTEXT_CHARS = int(os.getenv("MAX_DEPENDENCY_CONTEXT_CHARS", "3000"))


def _format_context(context: dict) -> str:
    dep_outputs = context.get("dependency_outputs")
    if not isinstance(dep_outputs, dict):
        return str(context)
    trimmed = {}
    for label, text in dep_outputs.items():
        s = str(text)
        trimmed[label] = (
            s[:MAX_DEPENDENCY_CONTEXT_CHARS] + "\n...[truncated]"
            if len(s) > MAX_DEPENDENCY_CONTEXT_CHARS
            else s
        )
    rest = {k: v for k, v in context.items() if k != "dependency_outputs"}
    return str({**rest, "dependency_outputs": trimmed})


_TASK_FOLDERS: dict[TaskType, str] = {
    TaskType.DATABASE: "sql",
    TaskType.BACKEND: "backend",
    TaskType.FRONTEND: "frontend",
    TaskType.TESTING: "tests",
    TaskType.INTEGRATION: "integration",
    TaskType.DOCUMENTATION: "docs",
    TaskType.REQUIREMENTS: "docs",
}


def _build_prompt(task: TaskMessage) -> str:
    if task.type == TaskType.REVIEW:
        return _build_review_prompt(task)
    prompt = f"Task type: {task.type}\nTitle: {task.title}\nDescription: {task.description}"
    if task.context:
        prompt += f"\nContext: {_format_context(task.context)}"
    if task.type == TaskType.DOCUMENTATION:
        prompt += (
            "\n\nRules: Write a clear, practical README.md in Markdown starting with `=== FILE: README.md ===`. "
            "It MUST include these sections with exact runnable commands based on the generated files:\n"
            "1. Project Overview & Architecture\n"
            "2. Prerequisites & Installation (dependencies, environment variables)\n"
            "3. Database Setup (how to run the SQL files in `sql/`)\n"
            "4. How to Run the System (exact commands to start the `backend/` server and open/run `frontend/`)\n"
            "5. How to Run Tests (`tests/`)\n"
            "6. API Endpoints & Usage Examples"
        )
    elif task.type != TaskType.REQUIREMENTS:
        folder = _TASK_FOLDERS.get(task.type, "src")
        prompt += (
            f"\n\nRules: Output ONLY clean, runnable source code with no explanations or conversational text. "
            f"Prefix each file with a line: === FILE: {folder}/<filename> === (place every file inside '{folder}/')."
        )
    return prompt


def create_app(
    settings: AgentSettings | None = None,
    ollama_transport: httpx.AsyncBaseTransport | None = None,
    master_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """`ollama_transport` lets tests fake the Ollama server instead of calling a real one."""

    settings = settings or AgentSettings.from_env()
    ollama_client = httpx.AsyncClient(
        base_url=settings.ollama_base_url,
        transport=ollama_transport,
        timeout=settings.ollama_timeout_seconds,
    )

    async def list_local_models() -> list[str]:
        try:
            resp = await ollama_client.get("/api/tags", timeout=3.0)
            resp.raise_for_status()
            return [m["name"] for m in resp.json().get("models", []) if m.get("name")]
        except Exception:
            return []

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if settings.model in ("auto", ""):
            detected = await list_local_models()
            if detected:
                settings.model = detected[0]
        if settings.master_url:
            try:
                from shared.network import get_tailscale_ip
                host_ip = get_tailscale_ip()
            except Exception:
                host_ip = os.getenv("TAILSCALE_IP", "127.0.0.1")
            payload = {
                "agent_id": settings.agent_id,
                "base_url": f"http://{host_ip}:{settings.agent_port}",
                "model": settings.model,
                "capabilities": infer_capabilities(settings.model).model_dump(),
            }
            try:
                async with httpx.AsyncClient(transport=master_transport, timeout=5.0) as client:
                    await client.post(f"{settings.master_url.rstrip('/')}/api/v1/agents", json=payload)
                logger.info("Auto-registered '%s' (%s) to master %s", settings.agent_id, settings.model, settings.master_url)
            except Exception as exc:
                logger.warning("Auto-registration to master %s failed: %s", settings.master_url, exc)
        yield

    app = FastAPI(title=f"Agent {settings.agent_id}", version="0.3.0", lifespan=lifespan)
    queue: list[TaskMessage] = []
    acks: dict = {}  # task_id -> TaskAcknowledgement
    results: dict[UUID, TaskResult] = {}
    ollama_lock = asyncio.Lock()

    async def run_task(task: TaskMessage) -> None:
        results[task.task_id] = TaskResult(task_id=task.task_id, status=ExecutionStatus.RUNNING)
        payload: dict = {"model": settings.model, "prompt": _build_prompt(task), "stream": False}
        num_predict = int(os.getenv("OLLAMA_NUM_PREDICT", "0"))
        if num_predict > 0:
            payload["options"] = {"num_predict": num_predict}
        if settings.model.lower().startswith("qwen3"):
            payload["think"] = False
        try:
            # Serialize local Ollama calls so concurrent tasks never starve and ReadTimeout each other.
            async with ollama_lock:
                response = await ollama_client.post("/api/generate", json=payload)
            response.raise_for_status()
            body = response.json()
            output = body.get("response", "") or body.get("thinking", "")

            if not output or not output.strip():
                results[task.task_id] = TaskResult(
                    task_id=task.task_id,
                    status=ExecutionStatus.FAILED,
                    error="model returned empty output",
                )
                return

            if task.type == TaskType.REVIEW:
                output = _parse_and_validate_review(output)
            elif settings.strict_output_quality:
                qc = validate_task_output(task.type, output)
                if not qc.valid:
                    results[task.task_id] = TaskResult(
                        task_id=task.task_id,
                        status=ExecutionStatus.FAILED,
                        error=f"output quality check failed ({qc.category}): {qc.reason}",
                    )
                    return

            results[task.task_id] = TaskResult(task_id=task.task_id, status=ExecutionStatus.COMPLETED, output=output)
        except ValueError as exc:
            results[task.task_id] = TaskResult(
                task_id=task.task_id,
                status=ExecutionStatus.FAILED,
                error=str(exc),
            )
        except httpx.HTTPError as exc:
            if os.getenv("AGENT_MOCK", "false").lower() in ("true", "1", "yes"):
                output = f"[{settings.agent_id} | {settings.model}] Simulated solution for: {task.title} ({task.type})"
                results[task.task_id] = TaskResult(task_id=task.task_id, status=ExecutionStatus.COMPLETED, output=output)
            else:
                results[task.task_id] = TaskResult(
                    task_id=task.task_id, status=ExecutionStatus.FAILED, error=f"ollama call failed: {exc!r}"
                )
        finally:
            queue.remove(task)

    @app.post("/agent/v1/tasks", response_model=TaskAcknowledgement)
    async def receive_task(task: TaskMessage, background_tasks: BackgroundTasks) -> TaskAcknowledgement:
        # async (not a thread-pool `def`) so the queue-size check and the append below run on the
        # event loop, together with run_task's queue.remove: concurrent sends cannot overfill the queue.
        previous = results.get(task.task_id)
        # Same task_id again = same task, answered from the first ack. A task that failed (or was
        # rejected earlier) may be sent again, so the master can retry it after a fix.
        if task.task_id in acks and previous is not None and previous.status != ExecutionStatus.FAILED:
            return acks[task.task_id].model_copy(update={"duplicate": True})

        reason = None
        if task.agent_id != settings.agent_id:
            reason = f"task addressed to '{task.agent_id}', this agent is '{settings.agent_id}'"
        elif task.type not in settings.supported_types:
            reason = f"task type '{task.type}' is not supported by this agent"
        elif len(queue) >= settings.max_queue:
            reason = f"queue is full ({settings.max_queue} tasks)"

        if reason:
            ack = TaskAcknowledgement(
                task_id=task.task_id,
                agent_id=settings.agent_id,
                status=AckStatus.REJECTED,
                reason=reason,
            )
        else:
            queue.append(task)
            results[task.task_id] = TaskResult(task_id=task.task_id, status=ExecutionStatus.QUEUED)
            background_tasks.add_task(run_task, task)
            ack = TaskAcknowledgement(
                task_id=task.task_id,
                agent_id=settings.agent_id,
                status=AckStatus.ACCEPTED,
                queue_position=len(queue),
            )
        acks[task.task_id] = ack
        return ack

    @app.get("/agent/v1/tasks/{task_id}/result", response_model=TaskResult)
    def get_result(task_id: UUID) -> TaskResult:
        result = results.get(task_id)
        if result is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no result for this task_id")
        return result

    @app.get("/agent/v1/models")
    async def models() -> dict:
        return {"agent_id": settings.agent_id, "active_model": settings.model, "models": await list_local_models()}

    @app.get("/agent/v1/health")
    def health() -> dict:
        return {
            "agent_id": settings.agent_id,
            "model": settings.model,
            "status": "busy" if queue else "idle",
            "queue_size": len(queue),
            "max_queue": settings.max_queue,
            "supported_types": sorted(settings.supported_types),
        }

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    from shared.network import get_tailscale_ip

    uvicorn.run(app, host=get_tailscale_ip(), port=int(os.getenv("AGENT_PORT", "8001")))
