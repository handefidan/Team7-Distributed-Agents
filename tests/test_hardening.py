"""Sprint 5 code-review fixes: input checks on the dashboard endpoints and recovery edge cases."""

import asyncio
import logging
import subprocess

import httpx
import pytest
from fastapi.testclient import TestClient

from master.decompose import DecomposeResponse, SubTask, mock_decomposition
from master.dependency import DependencyManager, TaskLifecycleStatus
from master.main import create_app as create_master
from master.orchestrator import DispatchResult, RunSettings, run_task
from shared import network
from shared.schemas import AgentRegistration, TaskType


def refuse_all(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


def test_auto_connect_rejects_a_client_ip_that_is_not_an_ip_address():
    app = create_master(transport=httpx.MockTransport(refuse_all), agents_file=None)
    with TestClient(app) as client:
        for bad in ("example.com", "http://100.85.10.5", "100.85.10.5:8001/x"):
            res = client.post("/api/v1/agents/connect", json={"client_ip": bad})
            assert res.status_code == 422, bad
        assert client.post("/api/v1/agents/connect", json={"client_ip": "100.85.10.5", "ports": [0]}).status_code == 422
        # a real address still works
        assert client.post("/api/v1/agents/connect", json={"client_ip": "100.85.10.5"}).status_code == 200


def test_join_script_master_url_cannot_break_out_of_its_quotes():
    app = create_master(transport=httpx.MockTransport(refuse_all), agents_file=None)
    with TestClient(app) as client:
        # bash runs $(...) and `...` even inside double quotes
        for host in ("a$(id)b:80", "a`id`b"):
            script = client.get("/api/v1/agents/join.sh", headers={"host": host}).text
            master_line = next(line for line in script.splitlines() if line.startswith("MASTER_URL="))
            value = master_line[len('MASTER_URL="'):-1]
            assert master_line.endswith('"')
            assert not any(ch in value for ch in '";$`()\\ '), value


def test_raw_preview_is_served_with_a_sandbox_csp():
    app = create_master(agents_file=None)
    with TestClient(app) as client:
        raw = client.get("/api/v1/plan/export/preview/raw")
        assert raw.status_code == 200
        assert raw.headers["content-security-policy"].startswith("sandbox")
        assert "allow-same-origin" not in raw.headers["content-security-policy"]


def test_unknown_dependency_label_is_logged(caplog):
    decomp = DecomposeResponse(
        project_title="p",
        summary="s",
        tasks=[SubTask(task_id="T1", title="t", category=TaskType.BACKEND, description="d", dependencies=["T9"])],
    )
    with caplog.at_level(logging.WARNING, logger="master.dependency"):
        DependencyManager().register_decomposition(decomp)
    assert "T9" in caplog.text


def test_busy_wait_limit_starts_again_after_a_real_attempt():
    """busy -> agent A fails -> busy, busy -> agent B completes. Each wait stays under the limit,
    so the task must not fail with `busy` just because the waits add up over the attempts."""
    dep = DependencyManager()
    dep.register_decomposition(mock_decomposition("x"))
    t1 = dep.label_map["T1"]
    agent_a = AgentRegistration(agent_id="agent-a", model="m")
    agent_b = AgentRegistration(agent_id="agent-b", model="m")
    script = [
        DispatchResult("all_busy"),
        DispatchResult("accepted", agent_a),
        DispatchResult("all_busy"),
        DispatchResult("all_busy"),
        DispatchResult("accepted", agent_b),
    ]

    async def send(spec, exclude):
        result = script.pop(0)
        if result.kind == "accepted":
            dep.mark_dispatched(spec.task_id, result.agent.agent_id)
        return result

    async def fetch_result(agent, task_id):
        if agent.agent_id == "agent-a":
            return {"status": "failed", "error": "model failed"}
        return {"status": "completed", "output": "done"}

    settings = RunSettings(
        max_attempts=3, busy_wait_seconds=0.03, max_busy_wait_seconds=0.05,
        poll_interval_seconds=0.01, result_timeout_seconds=1.0,
    )
    asyncio.run(run_task(dep, t1, send, fetch_result, settings))

    task = dep.tasks[t1]
    assert task.status == TaskLifecycleStatus.COMPLETED
    assert [(a.agent_id, a.outcome) for a in task.attempts] == [("agent-a", "agent_failed"), ("agent-b", "completed")]


# ---------------------------------------------------------------- Tailscale binding (shared/network.py)
def test_tailscale_ip_comes_from_the_env_override(monkeypatch):
    monkeypatch.setenv("TAILSCALE_IP", "100.64.1.2")
    assert network.get_tailscale_ip() == "100.64.1.2"


def test_missing_tailscale_fails_loudly_instead_of_binding_to_all_interfaces(monkeypatch):
    monkeypatch.delenv("TAILSCALE_IP", raising=False)
    monkeypatch.setattr(network.shutil, "which", lambda name: None)
    with pytest.raises(network.TailscaleIPError):
        network.get_tailscale_ip()


def test_tailscale_ip_is_read_from_the_cli(monkeypatch):
    monkeypatch.delenv("TAILSCALE_IP", raising=False)
    monkeypatch.setattr(network.shutil, "which", lambda name: "/usr/bin/tailscale")
    monkeypatch.setattr(
        network.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="100.98.137.24\n", stderr=""),
    )
    assert network.get_tailscale_ip() == "100.98.137.24"
