import json
from uuid import uuid4
import httpx
import pytest
from agent.main import AgentSettings, create_app
from master.decompose import DecomposeResponse, SubTask
from master.dependency import DependencyManager, TaskLifecycleStatus
from master.orchestrator import DispatchResult, RunSettings, run_plan
from shared.quality import validate_task_output
from shared.schemas import AgentRegistration, CapabilityScores, TaskMessage, TaskSpec, TaskType

@pytest.mark.parametrize('bad_output', [None, '', '   ', chr(10) + chr(9) + '  '])
def test_quality_rejects_empty_output(bad_output):
    for ttype in TaskType:
        res = validate_task_output(ttype, bad_output)
        assert not res.valid and res.category == 'empty_output'

def test_quality_rejects_too_short_output():
    res_b = validate_task_output(TaskType.BACKEND, 'def f(): pass')
    assert not res_b.valid and res_b.category == 'too_short'
    res_d = validate_task_output(TaskType.DOCUMENTATION, '# Short')
    assert not res_d.valid and res_d.category == 'too_short'

def test_quality_rejects_wrong_type_for_code_tasks():
    prose = 'Sure! Here is a high-level explanation of how a REST API works without any actual source code.'
    res = validate_task_output(TaskType.BACKEND, prose)
    assert not res.valid and res.category == 'wrong_type'
    html = '<!DOCTYPE html><html><head><title>502 Bad Gateway</title></head><body>Error</body></html>'
    res_h = validate_task_output(TaskType.BACKEND, html)
    assert not res_h.valid and res_h.category == 'wrong_type'

def test_quality_rejects_wrong_type_for_documentation_and_review():
    plain = 'This is just a plain paragraph with no headings, lists, code fences, or file markers at all.'
    assert validate_task_output(TaskType.DOCUMENTATION, plain).category == 'wrong_type'
    assert validate_task_output(TaskType.REVIEW, 'Looks good to me!').category == 'wrong_type'

def test_quality_accepts_valid_outputs_across_types():
    assert validate_task_output(TaskType.BACKEND, '=== FILE: backend/app.py ===' + chr(10) + 'from fastapi import FastAPI' + chr(10) + 'app = FastAPI()').valid
    assert validate_task_output(TaskType.DATABASE, '=== FILE: sql/schema.sql ===' + chr(10) + 'CREATE TABLE books (id INT PRIMARY KEY, title TEXT);').valid
    assert validate_task_output(TaskType.DOCUMENTATION, '=== FILE: README.md ===' + chr(10) + '# Library System' + chr(10) + '- Run pytest').valid
    rev = validate_task_output(TaskType.REVIEW, json.dumps({'decision': 'approved', 'reason': 'All requirements satisfied.'}))
    assert rev.valid and json.loads(rev.normalized_output)['decision'] == 'approved'

@pytest.mark.anyio
@pytest.mark.parametrize('model_response,expected_fragment', [
    ('   ', 'empty output'),
    ('def x(): pass', 'too_short'),
    ('I cannot write code right now, please try again later when the server is ready.', 'wrong_type'),
])
async def test_worker_agent_marks_low_quality_outputs_as_failed(model_response, expected_fragment):
    async def fake_ollama(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={'response': model_response})
    app = create_app(settings=AgentSettings(agent_id='agent-strict', model='qwen3:4b', strict_output_quality=True), ollama_transport=httpx.MockTransport(fake_ollama))
    task_id = uuid4()
    msg = TaskMessage(task_id=task_id, agent_id='agent-strict', type=TaskType.BACKEND, title='API', description='GET /items')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://agent') as client:
        ack = await client.post('/agent/v1/tasks', json=msg.model_dump(mode='json'))
        assert ack.json()['status'] == 'accepted'
        body = (await client.get(f'/agent/v1/tasks/{task_id}/result')).json()
        assert body['status'] == 'failed' and expected_fragment in (body['error'] or '')

@pytest.mark.anyio
async def test_orchestrator_retries_on_backup_agent_when_first_fails_quality_gate():
    dep = DependencyManager()
    mapped = dep.register_decomposition(DecomposeResponse(
        project_title='Quality Demo',
        summary='Test quality recovery',
        tasks=[SubTask(task_id='T1', title='Users API', category=TaskType.BACKEND, description='CRUD endpoints', dependencies=[])],
    ))
    t_uuid = mapped[0].task_uuid
    ag_bad = AgentRegistration(agent_id='agent-bad', base_url='http://100.85.21.10:8001', model='qwen3:4b', capabilities=CapabilityScores(coding=90, reasoning=80, context=80))
    ag_good = AgentRegistration(agent_id='agent-good', base_url='http://100.85.21.11:8001', model='qwen3:4b', capabilities=CapabilityScores(coding=85, reasoning=80, context=80))
    outputs = {'agent-bad': 'Here is a plain text explanation with no code at all, violating backend format.', 'agent-good': '=== FILE: backend/users.py ===' + chr(10) + 'from fastapi import APIRouter' + chr(10) + 'router = APIRouter()'}
    async def send(spec: TaskSpec, tried: set[str]) -> DispatchResult:
        for ag in (ag_bad, ag_good):
            if ag.agent_id not in tried:
                return DispatchResult(kind='accepted', agent=ag)
        return DispatchResult(kind='no_agent', detail='none left')
    async def fetch_result(agent: AgentRegistration, _tid) -> dict:
        return {'status': 'completed', 'output': outputs[agent.agent_id]}
    def quality_gate(spec: TaskSpec, output: str) -> tuple[bool, str | None]:
        res = validate_task_output(spec.type, output)
        return res.valid, f'{res.category}: {res.reason}' if not res.valid else None
    report = await run_plan(dep, send, fetch_result, settings=RunSettings(max_attempts=3, poll_interval_seconds=0.01), quality_check=quality_gate)
    assert report.finished and report.completed == ['T1'] and report.failed == []
    rec = dep.tasks[t_uuid]
    assert rec.status == TaskLifecycleStatus.COMPLETED and rec.attempts[0].outcome == 'quality_rejected' and rec.attempts[1].outcome == 'completed'
