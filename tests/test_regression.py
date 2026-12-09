import httpx
import pytest
from fastapi.testclient import TestClient
from agent.main import AgentSettings, create_app as create_agent_app
from master.classify import required_capabilities
from master.decompose import DecomposeResponse, SubTask, decompose_requirement
from master.dependency import DependencyManager, TaskLifecycleStatus
from master.exporter import build_project_zip, extract_project_files
from master.main import create_app as create_master_app
from master.orchestrator import DispatchResult, RunSettings, run_plan
from master.selection import select_agent
from shared.quality import validate_task_output
from shared.schemas import AgentRegistration, CapabilityScores, TaskSpec, TaskType

@pytest.mark.anyio
async def test_regression_sprint1_decompose_and_sprint2_classify_select():
    async def unreachable(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('offline')
    async with httpx.AsyncClient(base_url='http://ollama', transport=httpx.MockTransport(unreachable)) as client:
        decomposed = await decompose_requirement('Build a student attendance tracker with PostgreSQL, FastAPI, and pytest.', client=client, model='llama3.2')
    assert len(decomposed.tasks) >= 3
    agents = [
        AgentRegistration(agent_id='coder-node', base_url='http://100.85.21.10:8001', model='qwen3:4b', capabilities=CapabilityScores(coding=95, reasoning=82, context=80)),
        AgentRegistration(agent_id='general-node', base_url='http://100.85.21.11:8001', model='gemma3:4b', capabilities=CapabilityScores(coding=72, reasoning=92, context=90)),
    ]
    for item in decomposed.tasks:
        spec = TaskSpec(type=item.category, title=item.title, description=item.description, required_capabilities=required_capabilities(item.category))
        chosen = select_agent(agents, spec)
        assert chosen is not None and chosen.agent_id in {'coder-node', 'general-node'}

def test_regression_sprint3_dependency_graph_and_context_propagation():
    dep = DependencyManager()
    mapped = dep.register_decomposition(DecomposeResponse(
        project_title='Dep Test',
        summary='Sprint 3 graph',
        tasks=[
            SubTask(task_id='T1', title='DB Schema', category=TaskType.DATABASE, description='SQL schema', dependencies=[]),
            SubTask(task_id='T2', title='REST API', category=TaskType.BACKEND, description='Build API', dependencies=['T1']),
        ],
    ))
    t1_id, t2_id = mapped[0].task_uuid, mapped[1].task_uuid
    assert [t.label for t in dep.get_ready_tasks()] == ['T1']
    assert dep.tasks[t2_id].status == TaskLifecycleStatus.BLOCKED
    sql_art = '=== FILE: sql/schema.sql ===' + chr(10) + 'CREATE TABLE users (id SERIAL PRIMARY KEY);'
    dep.mark_completed(t1_id, sql_art)
    assert [t.label for t in dep.get_ready_tasks()] == ['T2']
    t2_spec = dep.to_task_spec(t2_id)
    assert t2_spec.depends_on == [t1_id] and t2_spec.context['dependency_outputs']['T1'] == sql_art

@pytest.mark.anyio
async def test_regression_sprint4_and_sprint5_end_to_end_pipeline_with_quality_review_recovery_and_export():
    dep = DependencyManager()
    dep.register_decomposition(DecomposeResponse(
        project_title='E2E Regression',
        summary='Sprint 4 and 5 pipeline',
        tasks=[
            SubTask(task_id='T1', title='DB Schema', category=TaskType.DATABASE, description='SQL tables', dependencies=[]),
            SubTask(task_id='T2', title='Backend API', category=TaskType.BACKEND, description='FastAPI endpoints', dependencies=['T1']),
            SubTask(task_id='T3', title='Project README', category=TaskType.DOCUMENTATION, description='Setup guide', dependencies=['T2']),
        ],
    ))
    w1 = AgentRegistration(agent_id='worker-flaky', base_url='http://100.85.21.21:8001', model='qwen3:4b', capabilities=CapabilityScores(coding=95, reasoning=85, context=85))
    w2 = AgentRegistration(agent_id='worker-reliable', base_url='http://100.85.21.22:8001', model='qwen3:4b', capabilities=CapabilityScores(coding=90, reasoning=85, context=85))
    flaky = {
        TaskType.DATABASE: 'SELECT 1;',
        TaskType.BACKEND: '=== FILE: backend/main.py ===' + chr(10) + '# incomplete stub' + chr(10) + 'x = 1',
        TaskType.DOCUMENTATION: '=== FILE: README.md ===' + chr(10) + '# System Guide' + chr(10) + '- Run master',
    }
    reliable = {
        TaskType.DATABASE: '=== FILE: sql/init.sql ===' + chr(10) + 'CREATE TABLE items (id INT PRIMARY KEY, name TEXT);',
        TaskType.BACKEND: '=== FILE: backend/main.py ===' + chr(10) + 'from fastapi import FastAPI' + chr(10) + 'app = FastAPI()',
        TaskType.DOCUMENTATION: '=== FILE: README.md ===' + chr(10) + '# System Guide' + chr(10) + '- Run master',
    }
    async def send(spec: TaskSpec, tried: set[str]) -> DispatchResult:
        for ag in (w1, w2):
            if ag.agent_id not in tried:
                return DispatchResult(kind='accepted', agent=ag)
        return DispatchResult(kind='no_agent', detail='none left')
    async def fetch_result(agent: AgentRegistration, task_id) -> dict:
        spec = dep.to_task_spec(task_id)
        return {'status': 'completed', 'output': (flaky if agent.agent_id == 'worker-flaky' else reliable)[spec.type]}
    def quality_check(spec: TaskSpec, output: str) -> tuple[bool, str | None]:
        res = validate_task_output(spec.type, output)
        return res.valid, f'{res.category}: {res.reason}' if not res.valid else None
    async def review_output(spec: TaskSpec, output: str) -> tuple[str, str | None]:
        if spec.type == TaskType.BACKEND and 'incomplete stub' in output:
            return 'rejected', 'Missing FastAPI application instance'
        return 'approved', 'Deliverable verified'
    report = await run_plan(dep, send, fetch_result, settings=RunSettings(max_attempts=3, poll_interval_seconds=0.01), review_output=review_output, quality_check=quality_check)
    assert report.finished and set(report.completed) == {'T1', 'T2', 'T3'} and report.failed == [] and report.blocked == []
    files = extract_project_files(dep, include_readme=True)
    assert 'sql/init.sql' in files and 'backend/main.py' in files and 'README.md' in files
    assert len(build_project_zip(files, root_folder='team7-regression')) > 100

def test_regression_master_and_worker_http_contracts():
    async def fake_ollama(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={'response': '=== FILE: backend/service.py ===' + chr(10) + 'def run() -> bool:' + chr(10) + '    return True'})
    w_app = create_agent_app(settings=AgentSettings(agent_id='reg-worker', model='qwen3:4b', strict_output_quality=True), ollama_transport=httpx.MockTransport(fake_ollama))
    m_app = create_master_app(agents_file=None, transport=httpx.ASGITransport(app=w_app))
    with TestClient(m_app) as client:
        reg = client.post('/api/v1/agents', json={'agent_id': 'reg-worker', 'base_url': 'http://worker:8001', 'model': 'qwen3:4b', 'capabilities': {'coding': 92, 'reasoning': 80, 'context': 80}})
        assert reg.status_code == 201
        disp = client.post('/api/v1/tasks/dispatch', json={'type': 'backend', 'title': 'Service', 'description': 'Write service', 'required_capabilities': {'coding': 80, 'reasoning': 0, 'context': 0}})
        assert disp.status_code == 200 and disp.json()['status'] == 'acknowledged'
