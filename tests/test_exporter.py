"""Tests for code extraction, ZIP packaging, and GitHub publishing (master/exporter.py & API)."""

import base64
import io
import json
import zipfile

import httpx
from fastapi.testclient import TestClient

from agent.main import AgentSettings
from agent.main import create_app as create_agent
from master.decompose import DecomposeResponse, SubTask
from master.dependency import DependencyManager
from master.exporter import (
    build_project_zip,
    extract_project_files,
    extract_task_files,
    sanitize_rel_path,
)
from master.main import create_app as create_master
from master.orchestrator import RunSettings
from shared.schemas import TaskType


def _make_fake_github(existing_repos: set[str] | None = None):
    """In-memory mock of GitHub REST API v3 (/user, /user/repos, /repos/.../contents/...)."""
    repos = set(existing_repos or ())
    stored: dict[str, dict[str, dict]] = {r: {} for r in repos}
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        auth = request.headers.get("authorization", "")
        if auth != "Bearer ghp_valid_token":
            return httpx.Response(401, json={"message": "Bad credentials"})

        path = request.url.path
        if request.method == "GET" and path == "/user":
            return httpx.Response(200, json={"login": "team7-bot"})

        if request.method == "POST" and path == "/user/repos":
            body = json.loads(request.content)
            full = f"team7-bot/{body['name']}"
            repos.add(full)
            stored.setdefault(full, {})
            return httpx.Response(
                201,
                json={"html_url": f"https://github.com/{full}", "default_branch": "main"},
            )

        if path.startswith("/repos/"):
            parts = path.split("/")
            # /repos/{owner}/{repo}
            full = f"{parts[2]}/{parts[3]}"
            if len(parts) == 4 and request.method == "GET":
                if full not in repos:
                    return httpx.Response(404, json={"message": "Not Found"})
                return httpx.Response(
                    200,
                    json={"html_url": f"https://github.com/{full}", "default_branch": "main"},
                )
            # /repos/{owner}/{repo}/contents/{file_path...}
            if len(parts) >= 6 and parts[4] == "contents":
                file_path = "/".join(parts[5:])
                if request.method == "GET":
                    entry = stored.get(full, {}).get(file_path)
                    if not entry:
                        return httpx.Response(404, json={"message": "Not Found"})
                    return httpx.Response(200, json={"sha": entry["sha"]})
                if request.method == "PUT":
                    body = json.loads(request.content)
                    decoded = base64.b64decode(body["content"]).decode("utf-8")
                    sha = f"sha-{len(decoded)}"
                    stored.setdefault(full, {})[file_path] = {
                        "content": decoded,
                        "sha": sha,
                        "prev_sha": body.get("sha"),
                    }
                    return httpx.Response(201, json={"content": {"path": file_path, "sha": sha}})

        return httpx.Response(404, json={"message": "Unhandled mock route"})

    return httpx.MockTransport(handler), stored, calls


def _sample_dep_manager() -> DependencyManager:
    dm = DependencyManager()
    dm.register_decomposition(
        DecomposeResponse(
            project_title="Library Demo App",
            summary="A small generated library app.",
            tasks=[
                SubTask(task_id="T1", title="Schema", category=TaskType.DATABASE, description="SQL tables"),
                SubTask(
                    task_id="T2",
                    title="API",
                    category=TaskType.BACKEND,
                    description="FastAPI routes",
                    dependencies=["T1"],
                ),
                SubTask(
                    task_id="T3",
                    title="UI",
                    category=TaskType.FRONTEND,
                    description="HTML page",
                    dependencies=["T2"],
                ),
            ],
        )
    )
    dm.mark_completed(
        dm.label_map["T1"],
        "Here is your SQL schema:\n```sql\n-- file: database/schema.sql\nCREATE TABLE books (id INT PRIMARY KEY);\n```\nEnjoy!",
    )
    dm.mark_completed(
        dm.label_map["T2"],
        "=== FILE: backend/app.py ===\n```python\nfrom fastapi import FastAPI\napp = FastAPI()\n```\n"
        "=== FILE: backend/models.py ===\nclass Book:\n    pass\n",
    )
    dm.mark_completed(
        dm.label_map["T3"],
        "```html\n<h1>Library</h1>\n```",
    )
    return dm


def test_sanitize_rel_path_blocks_traversal():
    assert sanitize_rel_path("../../etc/passwd") is None
    assert sanitize_rel_path("backend/../secret.py") is None
    assert sanitize_rel_path("/backend/app.py") == "backend/app.py"
    assert sanitize_rel_path("  src\\main.py ") == "src/main.py"
    assert sanitize_rel_path("models.py (migration)") == "models.py"


def test_folder_organization_enforces_domain_folders():
    dm = DependencyManager()
    dm.register_decomposition(
        DecomposeResponse(
            project_title="Clean Tree App",
            summary="Organized project",
            tasks=[
                SubTask(task_id="T1", title="Schema", category=TaskType.DATABASE, description="DB"),
                SubTask(task_id="T2", title="API", category=TaskType.BACKEND, description="API"),
                SubTask(task_id="T3", title="UI", category=TaskType.FRONTEND, description="UI"),
                SubTask(task_id="T4", title="Tests", category=TaskType.TESTING, description="Tests"),
                SubTask(task_id="T5", title="Docs", category=TaskType.DOCUMENTATION, description="Docs"),
            ],
        )
    )
    # Model omits folder names or uses aliases / parenthetical notes
    dm.mark_completed(dm.label_map["T1"], "=== FILE: schema.sql (initial) ===\nCREATE TABLE items (id INT);")
    dm.mark_completed(dm.label_map["T2"], "=== FILE: app.py ===\nprint('api')\n=== FILE: src/auth.py ===\nprint('auth')")
    dm.mark_completed(dm.label_map["T3"], "=== FILE: index.html ===\n<h1>Hi</h1>\n=== FILE: ui/app.js ===\nconsole.log(1)")
    dm.mark_completed(dm.label_map["T4"], "=== FILE: api.py ===\ndef test_ok(): assert True")
    dm.mark_completed(dm.label_map["T5"], "# Clean Tree App\n## How to Run\n```bash\nuvicorn backend.app:app\n```")

    files = extract_project_files(dm)
    assert "sql/schema.sql" in files
    assert "backend/app.py" in files
    assert "backend/auth.py" in files
    assert "frontend/index.html" in files
    assert "frontend/app.js" in files
    assert "tests/test_api.py" in files
    assert "README.md" in files
    assert "## How to Run" in files["README.md"]
    assert "sql/" in files["README.md"] and "frontend/" in files["README.md"] and "backend/" in files["README.md"]
    # Nothing stray at root except README.md
    root_files = [p for p in files if "/" not in p]
    assert root_files == ["README.md"]


def test_extract_project_files_strips_prose_and_parses_multifile():
    dm = _sample_dep_manager()
    files = extract_project_files(dm)

    assert "sql/schema.sql" in files
    assert files["sql/schema.sql"].strip() == "CREATE TABLE books (id INT PRIMARY KEY);"
    assert "Here is your SQL" not in files["sql/schema.sql"]

    assert "backend/app.py" in files
    assert "from fastapi import FastAPI" in files["backend/app.py"]
    assert "```" not in files["backend/app.py"]

    assert "backend/models.py" in files
    assert "class Book:" in files["backend/models.py"]

    assert any(p.startswith("frontend/") and p.endswith(".html") for p in files)
    assert "README.md" in files
    assert "Library Demo App" in files["README.md"]
    assert "## How to Run" in files["README.md"]
    assert "sqlite3 app.db < sql/schema.sql" in files["README.md"]


def test_build_project_zip_contains_clean_folder_tree():
    dm = _sample_dep_manager()
    files = extract_project_files(dm)
    raw_zip = build_project_zip(files, dm.project_title)

    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        names = set(zf.namelist())
        assert "library-demo-app/backend/app.py" in names
        assert "library-demo-app/backend/models.py" in names
        assert "library-demo-app/sql/schema.sql" in names
        assert "library-demo-app/README.md" in names
        assert "FastAPI" in zf.read("library-demo-app/backend/app.py").decode("utf-8")


def test_api_export_files_zip_and_github_publish():
    gh_transport, stored, _ = _make_fake_github()
    app = create_master(agents_file=None, github_transport=gh_transport)

    with TestClient(app) as client:
        # Before any completed tasks -> ZIP & GitHub return 400
        assert client.get("/api/v1/plan/export/zip").status_code == 400
        assert client.post("/api/v1/plan/export/github", json={"token": "ghp_valid_token"}).status_code == 400

        # Decompose (mock fallback) and complete two tasks with code
        tasks = client.post(
            "/api/v1/requirements/decompose_and_map",
            json={"requirement_text": "Todo API"},
        ).json()
        by_label = {t["label"]: t["task_uuid"] for t in tasks}

        client.post(
            f"/api/v1/tasks/{by_label['T1']}/complete",
            json={"output": "=== FILE: db/init.sql ===\nCREATE TABLE todos (id INT);"},
        )
        client.post(
            f"/api/v1/tasks/{by_label['T2']}/complete",
            json={"output": "```python\ndef list_todos():\n    return []\n```"},
        )

        # 1. Preview files endpoint
        preview = client.get("/api/v1/plan/export/files").json()
        paths = {f["path"] for f in preview["files"]}
        assert "sql/init.sql" in paths
        assert "README.md" in paths

        # 2. Download ZIP endpoint
        zip_resp = client.get("/api/v1/plan/export/zip")
        assert zip_resp.status_code == 200
        assert zip_resp.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(zip_resp.content), "r") as zf:
            assert any(n.endswith("sql/init.sql") for n in zf.namelist())

        # 3. Publish to GitHub (creates new repo & pushes all files)
        pub_resp = client.post(
            "/api/v1/plan/export/github",
            json={"token": "ghp_valid_token", "repo_name": "todo-generated", "private": True},
        )
        assert pub_resp.status_code == 200, pub_resp.text
        body = pub_resp.json()
        assert body["owner"] == "team7-bot"
        assert body["repo"] == "todo-generated"
        assert body["created_repo"] is True
        assert body["repo_url"] == "https://github.com/team7-bot/todo-generated"
        assert "sql/init.sql" in stored["team7-bot/todo-generated"]
        assert "CREATE TABLE todos" in stored["team7-bot/todo-generated"]["sql/init.sql"]["content"]

        # 4. Publishing again updates existing files cleanly with SHA
        pub2 = client.post(
            "/api/v1/plan/export/github",
            json={"token": "ghp_valid_token", "repo_name": "todo-generated"},
        )
        assert pub2.status_code == 200
        assert pub2.json()["created_repo"] is False
        assert stored["team7-bot/todo-generated"]["sql/init.sql"]["prev_sha"] is not None

        # 5. Invalid token fails with 401
        bad = client.post(
            "/api/v1/plan/export/github",
            json={"token": "ghp_wrong", "repo_name": "todo-generated"},
        )
        assert bad.status_code == 401

        # 6. Status endpoint shows last publish and never leaks token
        st = client.get("/api/v1/plan/export/github/status").json()
        assert st["last_publish"]["repo_url"] == "https://github.com/team7-bot/todo-generated"
        assert "ghp_valid_token" not in json.dumps(st)


def test_plan_run_auto_publishes_to_github(monkeypatch):
    gh_transport, stored, _ = _make_fake_github()
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_valid_token")
    monkeypatch.setenv("GITHUB_REPO", "auto-published-demo")

    def agent_ollama(req: httpx.Request) -> httpx.Response:
        prompt = json.loads(req.content)["prompt"]
        title = prompt.split("Title: ")[1].split("\n")[0]
        return httpx.Response(200, json={"response": f"```python\n# {title}\nprint('ok')\n```"})

    agent_app = create_agent(
        AgentSettings(agent_id="coder-1", model="qwen3:8b"),
        ollama_transport=httpx.MockTransport(agent_ollama),
    )
    fast = RunSettings(
        max_attempts=2,
        busy_wait_seconds=0.01,
        max_busy_wait_seconds=0.1,
        poll_interval_seconds=0.01,
        result_timeout_seconds=1.0,
    )
    master_app = create_master(
        transport=httpx.ASGITransport(app=agent_app),
        ollama_transport=httpx.MockTransport(lambda _: httpx.Response(500)),
        agents_file=None,
        run_settings=fast,
        github_transport=gh_transport,
    )
    with TestClient(master_app) as client:
        client.post(
            "/api/v1/agents",
            json={
                "agent_id": "coder-1",
                "base_url": "http://coder.test",
                "model": "qwen3:8b",
                "capabilities": {"coding": 95, "reasoning": 95, "context": 95},
            },
        )
        client.post("/api/v1/requirements/decompose_and_map", json={"requirement_text": "Calculator"})
        run_resp = client.post("/api/v1/plan/run", params={"wait": "true", "auto_publish_github": "true"})
        assert run_resp.status_code == 200
        assert len(run_resp.json()["completed"]) == 5

        status_resp = client.get("/api/v1/plan/export/github/status").json()
        assert status_resp["configured"] is True
        assert status_resp["last_publish"]["status"] == "published"
        assert status_resp["last_publish"]["repo_url"] == "https://github.com/team7-bot/auto-published-demo"
        repo_files = stored["team7-bot/auto-published-demo"]
        assert len(repo_files) >= 5  # sql/, backend/, frontend/, tests/ + README.md
        assert "README.md" in repo_files
        assert any(p.startswith("sql/") for p in repo_files)


def test_load_github_config_reads_json_file(tmp_path, monkeypatch):
    from master.exporter import load_github_config

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_OWNER", raising=False)

    cfg = tmp_path / "github_config.json"
    cfg.write_text(json.dumps({"github_token": "ghp_from_json", "github_owner": "ozel-hesap"}), encoding="utf-8")

    loaded = load_github_config(cfg)
    assert loaded == {"github_token": "ghp_from_json", "github_owner": "ozel-hesap"}


def test_build_preview_html_inlines_css_and_js_and_serves_via_api():
    from master.exporter import build_preview_html

    files = {
        "frontend/index.html": (
            '<!DOCTYPE html><html><head><link rel="stylesheet" href="style.css"></head>'
            '<body><h1>Hello</h1><script src="app.js"></script></body></html>'
        ),
        "frontend/style.css": "body { background: #111; color: #fff; }",
        "frontend/app.js": "console.log('preview works');",
        "backend/app.py": "print('api')",
    }
    prev = build_preview_html(files, "My Web Site")
    assert prev["has_frontend"] is True
    assert prev["entry_file"] == "frontend/index.html"
    assert "<style>" in prev["html"] and "background: #111" in prev["html"]
    assert "<script>" in prev["html"] and "preview works" in prev["html"]
    assert 'href="style.css"' not in prev["html"]
    assert 'src="app.js"' not in prev["html"]

    # Backend-only fallback produces a summary HTML page
    fallback = build_preview_html({"backend/app.py": "print(1)"}, "API Only")
    assert fallback["has_frontend"] is False
    assert "backend/app.py" in fallback["html"]

    # Master API preview endpoints
    app = create_master(agents_file=None)
    with TestClient(app) as client:
        tasks = client.post(
            "/api/v1/requirements/decompose_and_map",
            json={"requirement_text": "Landing Page"},
        ).json()
        by_label = {t["label"]: t["task_uuid"] for t in tasks}
        client.post(
            f"/api/v1/tasks/{by_label['T3']}/complete",
            json={
                "output": (
                    "=== FILE: frontend/index.html ===\n<h1>Live Preview Works!</h1>\n"
                    "=== FILE: frontend/styles.css ===\nh1 { color: lime; }"
                )
            },
        )
        j = client.get("/api/v1/plan/export/preview").json()
        assert j["has_frontend"] is True
        assert "Live Preview Works!" in j["html"]
        assert "color: lime" in j["html"]

        raw = client.get("/api/v1/plan/export/preview/raw")
        assert raw.status_code == 200
        assert "text/html" in raw.headers["content-type"]
        assert "Live Preview Works!" in raw.text
