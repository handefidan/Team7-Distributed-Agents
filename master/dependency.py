import logging
from datetime import UTC, datetime
from enum import Enum
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from master.decompose import DecomposeResponse
from shared.schemas import CapabilityScores, TaskSpec, TaskType


logger = logging.getLogger("master.dependency")


def _utcnow() -> datetime:
    return datetime.now(UTC)


class CyclicDependencyError(ValueError):
    pass


class TaskLifecycleStatus(str, Enum):
    PENDING = "pending"
    BLOCKED = "blocked"
    DISPATCHED = "dispatched"
    COMPLETED = "completed"
    FAILED = "failed"


class Attempt(BaseModel):
    agent_id: str | None = None
    outcome: str
    detail: str | None = None


class TaskMetrics(BaseModel):
    ready_at: datetime | None = None
    dispatched_at: datetime | None = None
    completed_at: datetime | None = None
    queue_wait_ms: float | None = None
    round_trip_ms: float | None = None
    execution_ms: float | None = None
    attempt_count: int = 0


class MappedTask(BaseModel):
    task_uuid: UUID = Field(default_factory=uuid4)
    label: str
    title: str
    category: TaskType
    description: str
    dependency_uuids: list[UUID] = Field(default_factory=list)
    required_capabilities: CapabilityScores = Field(default_factory=CapabilityScores)
    status: TaskLifecycleStatus = TaskLifecycleStatus.PENDING
    output: str | None = None
    assigned_agent: str | None = None
    attempts: list[Attempt] = Field(default_factory=list)
    metrics: TaskMetrics = Field(default_factory=TaskMetrics)


class DependencyManager:
    def __init__(self) -> None:
        self.tasks: dict[UUID, MappedTask] = {}
        self.label_map: dict[str, UUID] = {}
        self.project_title: str = "Automated Software Project"
        self.summary: str = ""

    def reset(self) -> None:
        self.tasks.clear()
        self.label_map.clear()
        self.project_title = "Automated Software Project"
        self.summary = ""

    @staticmethod
    def find_cycle(decomp: DecomposeResponse) -> list[str] | None:
        graph = {t.task_id: list(t.dependencies) for t in decomp.tasks}
        visiting: list[str] = []
        done: set[str] = set()

        def visit(label: str) -> list[str] | None:
            if label in visiting:
                return visiting[visiting.index(label):] + [label]
            if label in done:
                return None
            visiting.append(label)
            for dep in graph.get(label, []):
                if dep in graph:
                    found = visit(dep)
                    if found:
                        return found
            visiting.pop()
            done.add(label)
            return None

        for label in graph:
            found = visit(label)
            if found:
                return found
        return None

    def register_decomposition(self, decomp: DecomposeResponse) -> list[MappedTask]:
        cycle = self.find_cycle(decomp)
        if cycle:
            raise CyclicDependencyError("dependency cycle: " + " -> ".join(cycle))
        self.project_title = decomp.project_title
        self.summary = decomp.summary
        mapped_list: list[MappedTask] = []

        for subtask in decomp.tasks:
            self.label_map[subtask.task_id] = uuid4()

        for subtask in decomp.tasks:
            task_uuid = self.label_map[subtask.task_id]
            unknown = [d for d in subtask.dependencies if d not in self.label_map]
            if unknown:
                # The model sometimes invents labels; they are ignored, but logged so it is visible.
                logger.warning(
                    "task %s depends on unknown task label(s) %s; ignoring them", subtask.task_id, unknown
                )
            dep_uuids = [
                self.label_map[dep_label]
                for dep_label in subtask.dependencies
                if dep_label in self.label_map
            ]
            initial_status = (
                TaskLifecycleStatus.BLOCKED
                if len(dep_uuids) > 0
                else TaskLifecycleStatus.PENDING
            )
            mapped = MappedTask(
                task_uuid=task_uuid,
                label=subtask.task_id,
                title=subtask.title,
                category=subtask.category,
                description=subtask.description,
                dependency_uuids=dep_uuids,
                required_capabilities=subtask.required_capabilities,
                status=initial_status,
                metrics=TaskMetrics(ready_at=_utcnow() if initial_status == TaskLifecycleStatus.PENDING else None),
            )
            self.tasks[task_uuid] = mapped
            mapped_list.append(mapped)

        return mapped_list

    def is_ready_for_dispatch(self, task_uuid: UUID) -> bool:
        task = self.tasks.get(task_uuid)
        if not task:
            return False

        if task.status in (
            TaskLifecycleStatus.COMPLETED,
            TaskLifecycleStatus.DISPATCHED,
            TaskLifecycleStatus.FAILED,
        ):
            return False

        for dep_uuid in task.dependency_uuids:
            dep_task = self.tasks.get(dep_uuid)
            if not dep_task or dep_task.status != TaskLifecycleStatus.COMPLETED:
                return False

        return True

    def mark_dispatched(
        self,
        task_uuid: UUID,
        agent_id: str | None = None,
        round_trip_ms: float | None = None,
    ) -> None:
        task = self.tasks.get(task_uuid)
        if task and task.status != TaskLifecycleStatus.COMPLETED:
            task.status = TaskLifecycleStatus.DISPATCHED
            if agent_id:
                task.assigned_agent = agent_id
            if task.metrics.dispatched_at is None:
                now = _utcnow()
                task.metrics.dispatched_at = now
                if task.metrics.ready_at is not None:
                    wait_delta = (now - task.metrics.ready_at).total_seconds() * 1000
                    task.metrics.queue_wait_ms = round(max(0.0, wait_delta), 2)
            if round_trip_ms is not None:
                task.metrics.round_trip_ms = round_trip_ms

    def record_attempt(
        self,
        task_uuid: UUID,
        agent_id: str | None,
        outcome: str,
        detail: str | None = None,
    ) -> None:
        task = self.tasks.get(task_uuid)
        if task:
            task.attempts.append(Attempt(agent_id=agent_id, outcome=outcome, detail=detail))
            task.metrics.attempt_count = len(task.attempts)
            if agent_id and outcome == "completed":
                task.assigned_agent = agent_id

    def mark_retry(self, task_uuid: UUID) -> None:
        task = self.tasks.get(task_uuid)
        if task and task.status == TaskLifecycleStatus.DISPATCHED:
            task.status = TaskLifecycleStatus.PENDING

    def reset_failed(self) -> int:
        count = 0
        for task in self.tasks.values():
            if task.status == TaskLifecycleStatus.FAILED:
                task.status = TaskLifecycleStatus.PENDING
                task.metrics.ready_at = _utcnow()
                task.metrics.dispatched_at = None
                task.metrics.completed_at = None
                task.metrics.queue_wait_ms = None
                task.metrics.execution_ms = None
                count += 1
        for task in self.tasks.values():
            if task.status == TaskLifecycleStatus.PENDING and any(
                self.tasks[d].status != TaskLifecycleStatus.COMPLETED
                for d in task.dependency_uuids
                if d in self.tasks
            ):
                task.status = TaskLifecycleStatus.BLOCKED
                task.metrics.ready_at = None
        return count

    def mark_failed(self, task_uuid: UUID) -> None:
        task = self.tasks.get(task_uuid)
        if task:
            task.status = TaskLifecycleStatus.FAILED
            task.metrics.completed_at = _utcnow()
            if task.metrics.dispatched_at is not None:
                delta = (task.metrics.completed_at - task.metrics.dispatched_at).total_seconds() * 1000
                task.metrics.execution_ms = round(delta, 2)

    def to_task_spec(self, task_uuid: UUID) -> TaskSpec:
        task = self.tasks[task_uuid]
        outputs = {
            self.tasks[d].label: self.tasks[d].output
            for d in task.dependency_uuids
            if d in self.tasks and self.tasks[d].output
        }
        return TaskSpec(
            task_id=task.task_uuid,
            type=task.category,
            title=task.title,
            description=task.description,
            depends_on=task.dependency_uuids,
            required_capabilities=task.required_capabilities,
            context={"dependency_outputs": outputs} if outputs else {},
        )

    def mark_completed(self, task_uuid: UUID, output: str | None = None) -> None:
        if task_uuid in self.tasks:
            task = self.tasks[task_uuid]
            task.status = TaskLifecycleStatus.COMPLETED
            if output is not None:
                task.output = output
            task.metrics.completed_at = _utcnow()
            if task.metrics.dispatched_at is not None:
                delta = (task.metrics.completed_at - task.metrics.dispatched_at).total_seconds() * 1000
                task.metrics.execution_ms = round(delta, 2)

        for task in self.tasks.values():
            if task.status == TaskLifecycleStatus.BLOCKED and self.is_ready_for_dispatch(task.task_uuid):
                task.status = TaskLifecycleStatus.PENDING
                task.metrics.ready_at = _utcnow()

    def get_ready_tasks(self) -> list[MappedTask]:
        return [
            task
            for task_uuid, task in self.tasks.items()
            if self.is_ready_for_dispatch(task_uuid)
        ]
