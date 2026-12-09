from datetime import timedelta
from uuid import uuid4

from fastapi.testclient import TestClient

from master.dependency import Attempt, MappedTask, TaskLifecycleStatus, TaskMetrics, _utcnow
from master.main import create_app
from master.reporting import build_agent_report, render_markdown_report
from shared.schemas import AgentRegistration, CapabilityScores, TaskType


def test_build_agent_report_quality_vs_speed():
    agents = {
        "agent-fast": AgentRegistration(
            agent_id="agent-fast",
            base_url="http://127.0.0.1:8001",
            model="llama3.2:3b",
            capabilities=CapabilityScores(coding=75, reasoning=70, context=60),
        ),
        "agent-quality": AgentRegistration(
            agent_id="agent-quality",
            base_url="http://127.0.0.1:8002",
            model="qwen3:4b",
            capabilities=CapabilityScores(coding=92, reasoning=85, context=75),
        ),
    }

    now = _utcnow()
    t1_uuid = uuid4()
    t2_uuid = uuid4()
    t3_uuid = uuid4()

    tasks = {
        # Fast agent completes T1 quickly (120 ms), first try
        t1_uuid: MappedTask(
            task_uuid=t1_uuid,
            label="T1",
            title="Quick endpoint",
            category=TaskType.BACKEND,
            description="Build health endpoint",
            status=TaskLifecycleStatus.COMPLETED,
            assigned_agent="agent-fast",
            attempts=[Attempt(agent_id="agent-fast", outcome="completed")],
            metrics=TaskMetrics(
                dispatched_at=now,
                completed_at=now + timedelta(milliseconds=120),
                round_trip_ms=12.5,
                execution_ms=120.0,
                attempt_count=1,
            ),
        ),
        # Fast agent fails T2, then quality agent completes it (400 ms)
        t2_uuid: MappedTask(
            task_uuid=t2_uuid,
            label="T2",
            title="Complex query",
            category=TaskType.BACKEND,
            description="Write aggregation query",
            status=TaskLifecycleStatus.COMPLETED,
            assigned_agent="agent-quality",
            attempts=[
                Attempt(agent_id="agent-fast", outcome="rejected", detail="Syntax error"),
                Attempt(agent_id="agent-quality", outcome="completed"),
            ],
            metrics=TaskMetrics(
                dispatched_at=now,
                completed_at=now + timedelta(milliseconds=400),
                round_trip_ms=18.0,
                execution_ms=400.0,
                attempt_count=2,
            ),
        ),
        # Quality agent completes T3 on first try (300 ms)
        t3_uuid: MappedTask(
            task_uuid=t3_uuid,
            label="T3",
            title="Unit tests",
            category=TaskType.TESTING,
            description="Add pytest coverage",
            status=TaskLifecycleStatus.COMPLETED,
            assigned_agent="agent-quality",
            attempts=[Attempt(agent_id="agent-quality", outcome="completed")],
            metrics=TaskMetrics(
                dispatched_at=now,
                completed_at=now + timedelta(milliseconds=300),
                round_trip_ms=15.0,
                execution_ms=300.0,
                attempt_count=1,
            ),
        ),
    }

    report = build_agent_report(tasks, agents, project_title="Benchmark Run")

    assert report.total_plan_tasks == 3
    assert report.fastest_agent_id == "agent-fast"
    assert report.highest_quality_agent_id == "agent-quality"

    by_id = {a.agent_id: a for a in report.agents}
    fast = by_id["agent-fast"]
    qual = by_id["agent-quality"]

    assert fast.avg_execution_ms == 120.0
    assert fast.success_rate == 50.0  # 1 completed, 1 reassigned failure
    assert qual.avg_execution_ms == 350.0
    assert qual.success_rate == 100.0
    assert len(qual.categories) == 2

    md = render_markdown_report(report)
    assert "# Agent Quality & Speed Report — Benchmark Run" in md
    assert "`agent-fast`" in md
    assert "`agent-quality`" in md


def test_agent_report_endpoints():
    app = create_app(agents_file=None)
    with TestClient(app) as client:
        assert client.post(
            "/api/v1/agents",
            json={
                "agent_id": "agent-1",
                "base_url": "http://127.0.0.1:8001",
                "model": "qwen3:4b",
                "capabilities": {"coding": 90, "reasoning": 85, "context": 75},
            },
        ).status_code == 201

        json_res = client.get("/api/v1/reports/agents")
        assert json_res.status_code == 200
        body = json_res.json()
        assert body["agents"][0]["agent_id"] == "agent-1"

        md_res = client.get("/api/v1/reports/agents/markdown")
        assert md_res.status_code == 200
        assert "| `agent-1` | `qwen3:4b` |" in md_res.text
