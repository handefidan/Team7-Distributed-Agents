import json
import httpx
from fastapi.testclient import TestClient

from master.main import create_app


def _mock_ollama_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "llama3.2"}]})
        if request.url.path == "/api/generate":
            decomp = {
                "project_title": "Metrics Test Project",
                "summary": "Plan with two tasks",
                "tasks": [
                    {
                        "task_id": "T1",
                        "title": "Build API",
                        "category": "backend",
                        "description": "Implement REST endpoint",
                        "dependencies": [],
                        "required_capabilities": {"coding": 80, "reasoning": 60, "context": 50},
                    },
                    {
                        "task_id": "T2",
                        "title": "Add Auth Endpoint",
                        "category": "backend",
                        "description": "Implement login endpoint",
                        "dependencies": ["T1"],
                        "required_capabilities": {"coding": 70, "reasoning": 70, "context": 50},
                    },
                ],
            }
            return httpx.Response(200, json={"response": json.dumps(decomp)})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _mock_agent_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/agent/v1/health":
            return httpx.Response(200, json={"status": "idle", "queue_size": 0})
        if request.url.path == "/agent/v1/tasks":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "task_id": body["task_id"],
                    "agent_id": "agent-qwen",
                    "status": "accepted",
                    "queue_position": 1,
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_plan_tasks_exposes_metrics_across_lifecycle():
    app = create_app(
        transport=_mock_agent_transport(),
        ollama_transport=_mock_ollama_transport(),
        agents_file=None,
    )
    with TestClient(app) as client:
        reg = client.post(
            "/api/v1/agents",
            json={
                "agent_id": "agent-qwen",
                "base_url": "http://127.0.0.1:8001",
                "model": "qwen3:4b",
                "capabilities": {"coding": 92, "reasoning": 74, "context": 72},
            },
        )
        assert reg.status_code == 201

        mapped = client.post(
            "/api/v1/requirements/decompose_and_map",
            json={"requirement_text": "Create a REST API with tests"},
        )
        assert mapped.status_code == 200
        tasks_map = {t["label"]: t["task_uuid"] for t in mapped.json()}
        t1_uuid = tasks_map["T1"]
        t2_uuid = tasks_map["T2"]

        tasks_initial = {t["label"]: t for t in client.get("/api/v1/plan/tasks").json()}
        assert "metrics" in tasks_initial["T1"]
        assert tasks_initial["T1"]["metrics"]["dispatched_at"] is None
        assert tasks_initial["T1"]["metrics"]["completed_at"] is None
        assert tasks_initial["T1"]["metrics"]["round_trip_ms"] is None
        assert tasks_initial["T1"]["metrics"]["execution_ms"] is None
        assert tasks_initial["T1"]["metrics"]["attempt_count"] == 0

        spec_t1 = client.get(f"/api/v1/plan/tasks/{t1_uuid}/spec").json()
        disp_t1 = client.post("/api/v1/tasks/dispatch", json=spec_t1)
        assert disp_t1.status_code == 200

        tasks_after_dispatch = {t["label"]: t for t in client.get("/api/v1/plan/tasks").json()}
        m_t1_disp = tasks_after_dispatch["T1"]["metrics"]
        assert m_t1_disp["dispatched_at"] is not None
        assert isinstance(m_t1_disp["round_trip_ms"], float)
        assert m_t1_disp["round_trip_ms"] >= 0
        assert isinstance(m_t1_disp["queue_wait_ms"], float)
        assert m_t1_disp["queue_wait_ms"] >= 0

        comp_t1 = client.post(f"/api/v1/tasks/{t1_uuid}/complete", json={"output": "API ready"})
        assert comp_t1.status_code == 200

        spec_t2 = client.get(f"/api/v1/plan/tasks/{t2_uuid}/spec").json()
        disp_t2 = client.post("/api/v1/tasks/dispatch", json=spec_t2)
        assert disp_t2.status_code == 200
        fail_t2 = client.post(f"/api/v1/tasks/{t2_uuid}/fail")
        assert fail_t2.status_code == 200

        tasks_final = {t["label"]: t for t in client.get("/api/v1/plan/tasks").json()}
        m_t1_done = tasks_final["T1"]["metrics"]
        assert m_t1_done["completed_at"] is not None
        assert isinstance(m_t1_done["execution_ms"], float)
        assert m_t1_done["execution_ms"] >= 0

        m_t2_fail = tasks_final["T2"]["metrics"]
        assert m_t2_fail["completed_at"] is not None
        assert isinstance(m_t2_fail["execution_ms"], float)
        assert m_t2_fail["execution_ms"] >= 0


def test_warmup_endpoint_preloads_models():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:4b"}, {"name": "llama3.2:3b"}]})
        if request.url.path == "/api/generate":
            body = json.loads(request.content)
            seen.append(body["model"])
            assert body.get("keep_alive") == "30m"
            return httpx.Response(200, json={"response": "OK"})
        return httpx.Response(404)

    app = create_app(ollama_transport=httpx.MockTransport(handler), agents_file=None)
    with TestClient(app) as client:
        res = client.post("/api/v1/system/warmup")
        assert res.status_code == 200
        body = res.json()
        assert len(body["warmed"]) == 2
        assert all(w["status"] == "warm" for w in body["warmed"])
        assert seen == ["qwen3:4b", "llama3.2:3b"]
