from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from master.dependency import MappedTask, TaskLifecycleStatus
from shared.schemas import AgentRegistration


class CategoryBreakdown(BaseModel):
    category: str
    total_tasks: int
    completed_tasks: int
    failed_tasks: int
    avg_execution_ms: float | None = None


class AgentQualitySpeedMetrics(BaseModel):
    agent_id: str
    model: str
    total_assigned: int = 0
    completed_tasks: int = 0
    failed_tasks: int = 0
    in_progress_tasks: int = 0
    # Speed metrics
    avg_execution_ms: float | None = None
    min_execution_ms: float | None = None
    max_execution_ms: float | None = None
    avg_round_trip_ms: float | None = None
    # Quality metrics
    success_rate: float = 0.0          # completed / terminal_tasks (%)
    first_pass_rate: float = 0.0       # completed on first try (%)
    avg_attempts: float = 0.0          # mean attempts per assigned task
    failed_attempts: int = 0           # failed/rejected attempts recorded for this agent
    # Composite ranking scores (0-100)
    quality_score: float = 0.0
    speed_score: float = 0.0
    overall_score: float = 0.0
    categories: list[CategoryBreakdown] = Field(default_factory=list)


class AgentPerformanceReport(BaseModel):
    generated_at: str
    project_title: str = ""
    total_plan_tasks: int = 0
    fastest_agent_id: str | None = None
    highest_quality_agent_id: str | None = None
    recommended_agent_id: str | None = None
    agents: list[AgentQualitySpeedMetrics] = Field(default_factory=list)


def build_agent_report(
    tasks: dict[UUID, MappedTask],
    agents: dict[str, AgentRegistration],
    project_title: str = "",
) -> AgentPerformanceReport:
    # Track primary task assignments & attempt-level failures per agent
    grouped_tasks: dict[str, list[MappedTask]] = {agent_id: [] for agent_id in agents}
    agent_failed_attempts: dict[str, int] = {agent_id: 0 for agent_id in agents}

    for task in tasks.values():
        if task.assigned_agent:
            grouped_tasks.setdefault(task.assigned_agent, []).append(task)
            agent_failed_attempts.setdefault(task.assigned_agent, 0)

        for attempt in task.attempts:
            if attempt.agent_id:
                grouped_tasks.setdefault(attempt.agent_id, [])
                agent_failed_attempts.setdefault(attempt.agent_id, 0)
                if attempt.outcome != "completed":
                    agent_failed_attempts[attempt.agent_id] += 1

    raw_items: list[AgentQualitySpeedMetrics] = []

    for aid, assigned_tasks in grouped_tasks.items():
        reg = agents.get(aid)
        model_name = reg.model if reg else "unknown"

        completed = 0
        failed = 0
        in_progress = 0
        exec_times: list[float] = []
        rtt_times: list[float] = []
        attempt_counts: list[int] = []
        first_pass_completed = 0
        cat_map: dict[str, dict[str, Any]] = {}

        for t in assigned_tasks:
            st = t.status
            exec_ms = t.metrics.execution_ms
            rtt_ms = t.metrics.round_trip_ms
            attempts = t.metrics.attempt_count
            if attempts == 0 and st in (
                TaskLifecycleStatus.COMPLETED,
                TaskLifecycleStatus.FAILED,
                TaskLifecycleStatus.DISPATCHED,
            ):
                attempts = 1

            cat = t.category.value
            cat_entry = cat_map.setdefault(
                cat, {"total": 0, "completed": 0, "failed": 0, "exec_times": []}
            )
            cat_entry["total"] += 1

            if st == TaskLifecycleStatus.COMPLETED:
                completed += 1
                cat_entry["completed"] += 1
                if attempts <= 1:
                    first_pass_completed += 1
            elif st == TaskLifecycleStatus.FAILED:
                failed += 1
                cat_entry["failed"] += 1
            else:
                in_progress += 1

            if exec_ms is not None:
                exec_times.append(float(exec_ms))
                cat_entry["exec_times"].append(float(exec_ms))
            if rtt_ms is not None:
                rtt_times.append(float(rtt_ms))
            if attempts > 0:
                attempt_counts.append(int(attempts))

        extra_failed_attempts = agent_failed_attempts.get(aid, 0)
        # Include tasks where this agent failed an attempt before another agent took over
        reassigned_away = max(0, extra_failed_attempts - failed)
        effective_terminal = completed + failed + reassigned_away

        success_rate = (
            round((completed / effective_terminal) * 100, 2) if effective_terminal > 0 else 0.0
        )
        first_pass_rate = (
            round((first_pass_completed / effective_terminal) * 100, 2)
            if effective_terminal > 0
            else 0.0
        )
        avg_attempts = (
            round(sum(attempt_counts) / len(attempt_counts), 2) if attempt_counts else 0.0
        )

        avg_exec = round(sum(exec_times) / len(exec_times), 2) if exec_times else None
        min_exec = round(min(exec_times), 2) if exec_times else None
        max_exec = round(max(exec_times), 2) if exec_times else None
        avg_rtt = round(sum(rtt_times) / len(rtt_times), 2) if rtt_times else None

        quality_score = (
            round((0.7 * success_rate) + (0.3 * first_pass_rate), 2)
            if effective_terminal > 0
            else 0.0
        )

        categories = [
            CategoryBreakdown(
                category=c_name,
                total_tasks=c_data["total"],
                completed_tasks=c_data["completed"],
                failed_tasks=c_data["failed"],
                avg_execution_ms=(
                    round(sum(c_data["exec_times"]) / len(c_data["exec_times"]), 2)
                    if c_data["exec_times"]
                    else None
                ),
            )
            for c_name, c_data in sorted(cat_map.items())
        ]

        raw_items.append(
            AgentQualitySpeedMetrics(
                agent_id=aid,
                model=model_name,
                total_assigned=len(assigned_tasks),
                completed_tasks=completed,
                failed_tasks=failed,
                in_progress_tasks=in_progress,
                avg_execution_ms=avg_exec,
                min_execution_ms=min_exec,
                max_execution_ms=max_exec,
                avg_round_trip_ms=avg_rtt,
                success_rate=success_rate,
                first_pass_rate=first_pass_rate,
                avg_attempts=avg_attempts,
                failed_attempts=extra_failed_attempts,
                quality_score=quality_score,
                categories=categories,
            )
        )

    valid_execs = [
        item.avg_execution_ms
        for item in raw_items
        if item.avg_execution_ms is not None and item.avg_execution_ms > 0 and item.completed_tasks > 0
    ]
    fastest_ms = min(valid_execs) if valid_execs else None

    for item in raw_items:
        if fastest_ms and item.avg_execution_ms and item.avg_execution_ms > 0 and item.completed_tasks > 0:
            item.speed_score = round(min(100.0, (fastest_ms / item.avg_execution_ms) * 100), 2)
        else:
            item.speed_score = 0.0
        item.overall_score = round((0.6 * item.quality_score) + (0.4 * item.speed_score), 2)

    raw_items.sort(key=lambda x: (x.overall_score, x.quality_score, x.speed_score), reverse=True)

    active_items = [
        i for i in raw_items if (i.completed_tasks + i.failed_tasks + i.failed_attempts) > 0
    ]
    fastest_agent = min(
        (i for i in active_items if i.avg_execution_ms is not None and i.completed_tasks > 0),
        key=lambda x: x.avg_execution_ms,  # type: ignore[arg-type]
        default=None,
    )
    highest_quality_agent = max(active_items, key=lambda x: x.quality_score, default=None)
    recommended_agent = active_items[0] if active_items else None

    return AgentPerformanceReport(
        generated_at=datetime.now(UTC).isoformat(),
        project_title=project_title,
        total_plan_tasks=len(tasks),
        fastest_agent_id=fastest_agent.agent_id if fastest_agent else None,
        highest_quality_agent_id=highest_quality_agent.agent_id if highest_quality_agent else None,
        recommended_agent_id=recommended_agent.agent_id if recommended_agent else None,
        agents=raw_items,
    )


def render_markdown_report(report: AgentPerformanceReport) -> str:
    title_suffix = f" — {report.project_title}" if report.project_title else ""
    lines = [
        f"# Agent Quality & Speed Report{title_suffix}",
        f"- **Generated At (UTC):** {report.generated_at}",
        f"- **Total Plan Tasks:** {report.total_plan_tasks}",
        f"- **Fastest Agent:** `{report.fastest_agent_id or 'N/A'}`",
        f"- **Highest Quality Agent:** `{report.highest_quality_agent_id or 'N/A'}`",
        f"- **Overall Recommended Agent:** `{report.recommended_agent_id or 'N/A'}`",
        "",
        "## Agent Comparison Table",
        "| Agent ID | Model | Assigned | Completed | Failed | Success Rate | First-Pass Rate | Avg Attempts | Avg Exec (ms) | Avg RTT (ms) | Quality | Speed | Overall |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for a in report.agents:
        exec_str = f"{a.avg_execution_ms:.2f}" if a.avg_execution_ms is not None else "N/A"
        rtt_str = f"{a.avg_round_trip_ms:.2f}" if a.avg_round_trip_ms is not None else "N/A"
        lines.append(
            f"| `{a.agent_id}` | `{a.model}` | {a.total_assigned} | {a.completed_tasks} | {a.failed_tasks} "
            f"| {a.success_rate:.1f}% | {a.first_pass_rate:.1f}% | {a.avg_attempts:.2f} "
            f"| {exec_str} | {rtt_str} | {a.quality_score:.1f} | {a.speed_score:.1f} | **{a.overall_score:.1f}** |"
        )
    return "\n".join(lines) + "\n"
