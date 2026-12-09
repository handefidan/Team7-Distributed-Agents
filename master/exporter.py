"""Project code packager & publisher (ZIP download + GitHub REST API push).

Takes completed task outputs from DependencyManager, strips conversational prose,
extracts clean code files (supporting both multi-file markers and markdown code
blocks), and either packages them into a ZIP archive or pushes them to a
dedicated GitHub account via the GitHub REST API.
"""

from __future__ import annotations

import base64
import html as html_lib
import io
import json
import os
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

import httpx

from master.dependency import DependencyManager, MappedTask, TaskLifecycleStatus
from shared.schemas import TaskType

GITHUB_API_URL = os.getenv("GITHUB_API_URL", "https://api.github.com")
GITHUB_CONFIG_PATH = Path(
    os.getenv("GITHUB_CONFIG_FILE", str(Path(__file__).resolve().parent.parent / "github_config.json"))
)


def load_github_config(path: str | Path | None = None) -> dict[str, str]:
    """Read GitHub token & owner from env vars, falling back to `github_config.json`."""
    cfg_file = Path(path) if path else Path(os.getenv("GITHUB_CONFIG_FILE", str(GITHUB_CONFIG_PATH)))
    file_data: dict = {}
    if cfg_file.exists():
        try:
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                file_data = loaded
        except Exception:
            file_data = {}

    token = (os.getenv("GITHUB_TOKEN") or str(file_data.get("github_token") or "")).strip()
    owner = (os.getenv("GITHUB_OWNER") or str(file_data.get("github_owner") or "")).strip()
    return {"github_token": token, "github_owner": owner}

# Multi-file header:  === FILE: backend/app.py ===   or   --- FILE: path ---
_FILE_MARKER_RE = re.compile(
    r"^\s*(?:===+|---+)\s*FILE:\s*([^\r\n=]+?)\s*(?:===+|---+)?\s*$",
    re.MULTILINE | re.IGNORECASE,
)

# Markdown fenced code block: ```python [filename=foo.py] \n ... ```
_CODE_FENCE_RE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)

# Optional first-line filename comment inside a code block: # file: backend/app.py
_INLINE_FILE_RE = re.compile(
    r"^\s*(?:#|//|/\*|--|<!--)\s*(?:file(?:name)?|path)\s*:\s*([A-Za-z0-9_./-]+)",
    re.IGNORECASE,
)

_LANG_EXT: dict[str, str] = {
    "python": ".py",
    "py": ".py",
    "javascript": ".js",
    "js": ".js",
    "typescript": ".ts",
    "ts": ".ts",
    "tsx": ".tsx",
    "jsx": ".jsx",
    "html": ".html",
    "css": ".css",
    "sql": ".sql",
    "json": ".json",
    "yaml": ".yml",
    "yml": ".yml",
    "bash": ".sh",
    "sh": ".sh",
    "markdown": ".md",
    "md": ".md",
    "dockerfile": "",
}

_CATEGORY_DEFAULTS: dict[TaskType, tuple[str, str]] = {
    TaskType.DATABASE: ("sql", ".sql"),
    TaskType.BACKEND: ("backend", ".py"),
    TaskType.FRONTEND: ("frontend", ".html"),
    TaskType.TESTING: ("tests", ".py"),
    TaskType.INTEGRATION: ("integration", ".py"),
    TaskType.DOCUMENTATION: ("docs", ".md"),
    TaskType.REQUIREMENTS: ("docs", ".md"),
    TaskType.REVIEW: ("reviews", ".json"),
}

_FOLDER_ALIASES: dict[str, str] = {
    "db": "sql",
    "database": "sql",
    "migrations": "sql",
    "api": "backend",
    "server": "backend",
    "ui": "frontend",
    "web": "frontend",
    "client": "frontend",
    "test": "tests",
    "spec": "tests",
    "doc": "docs",
}

_KNOWN_TOP_FOLDERS = {folder for folder, _ in _CATEGORY_DEFAULTS.values()}


class ExportError(RuntimeError):
    """Raised when packaging or publishing fails."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class GitHubPublishResult:
    owner: str
    repo: str
    branch: str
    repo_url: str
    created_repo: bool
    files_uploaded: list[str]


def slugify(text: str, fallback: str = "generated-project") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:60] or fallback


def sanitize_rel_path(raw_path: str) -> str | None:
    """Normalize a relative path, drop inline comments like '(migration)', and reject traversal."""
    cleaned = raw_path.strip().strip("`'\" ")
    # Strip trailing parenthetical / prose notes models sometimes add: "models.py (migration)"
    cleaned = re.sub(r"\s+[\(\[\-#].*$", "", cleaned).strip()
    if " " in cleaned:
        cleaned = cleaned.split()[0]
    cleaned = cleaned.replace("\\", "/")
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    safe_parts = [re.sub(r"[^A-Za-z0-9_.-]", "_", p) for p in parts]
    return "/".join(safe_parts)


def _place_in_category_folder(rel_path: str, task: MappedTask) -> str:
    """Guarantee every generated file sits inside a clean top-level domain folder
    (e.g. `frontend/`, `backend/`, `database/`, `tests/`, `docs/`)."""
    target_folder, _ = _CATEGORY_DEFAULTS.get(task.category, ("src", ".txt"))
    parts = rel_path.split("/")
    top = parts[0].lower()

    # Keep README.md at repository root if explicitly named so
    if len(parts) == 1 and top == "readme.md":
        return "README.md"

    # Normalize common aliases (db/ -> database/, test/ -> tests/, ui/ -> frontend/)
    if len(parts) > 1 and top in _FOLDER_ALIASES:
        parts[0] = _FOLDER_ALIASES[top]
        return "/".join(parts)

    # Already placed under a valid domain folder (e.g. backend/routes.py, frontend/index.html)
    if len(parts) > 1 and top in _KNOWN_TOP_FOLDERS:
        parts[0] = top
        return "/".join(parts)

    # Strip generic wrapper folders like "src/" or "app/" so files don't get nested randomly
    if len(parts) > 1 and top in ("src", "project", "output"):
        parts = parts[1:]

    # Ensure tests start with test_ if inside tests/
    if target_folder == "tests" and parts[-1].endswith(".py") and not parts[-1].startswith("test_"):
        parts[-1] = f"test_{parts[-1]}"

    return f"{target_folder}/{'/'.join(parts)}"


def _strip_single_fence(text: str) -> str:
    stripped = text.strip()
    m = _CODE_FENCE_RE.fullmatch(stripped)
    if m:
        return m.group(2).strip("\r\n") + "\n"
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[^\n]*\n?", "", stripped)
        stripped = re.sub(r"\n?```\s*$", "", stripped)
    return stripped.strip("\r\n") + "\n"


def _default_path_for_task(task: MappedTask, lang: str = "", index: int = 0) -> str:
    folder, default_ext = _CATEGORY_DEFAULTS.get(task.category, ("src", ".txt"))
    ext = _LANG_EXT.get(lang.lower().strip(), default_ext) if lang else default_ext
    stem = slugify(f"{task.label}-{task.title}", fallback=task.label.lower()).replace("-", "_")
    suffix = f"_{index + 1}" if index > 0 else ""
    if task.category == TaskType.TESTING and not stem.startswith("test_"):
        stem = f"test_{stem}"
    return f"{folder}/{stem}{suffix}{ext}"


def extract_task_files(task: MappedTask) -> dict[str, str]:
    """Extract clean code file(s) from a single completed task's output,
    always organized into the task's domain folder."""
    raw = (task.output or "").strip()
    if not raw:
        return {}

    files: dict[str, str] = {}

    # 1. Explicit multi-file markers: === FILE: backend/app.py ===
    markers = list(_FILE_MARKER_RE.finditer(raw))
    if markers:
        for i, match in enumerate(markers):
            rel = sanitize_rel_path(match.group(1))
            start = match.end()
            end = markers[i + 1].start() if i + 1 < len(markers) else len(raw)
            content = _strip_single_fence(raw[start:end])
            if rel and content.strip():
                files[_place_in_category_folder(rel, task)] = content
        if files:
            return files

    # Documentation outputs become root README.md when no explicit file markers were used,
    # unless README.md is already handled; requirements stay in docs/.
    if task.category == TaskType.DOCUMENTATION:
        files["README.md"] = raw + "\n"
        return files
    if task.category == TaskType.REQUIREMENTS:
        path = _default_path_for_task(task, lang="md")
        files[path] = raw + "\n"
        return files

    # 2. Markdown code blocks (discarding surrounding prose)
    fences = list(_CODE_FENCE_RE.finditer(raw))
    if fences:
        for idx, match in enumerate(fences):
            info = match.group(1).strip()
            code = match.group(2).strip("\r\n")
            if not code.strip():
                continue

            # Support ```python filename=backend/app.py or ```python:backend/app.py
            explicit_path = None
            lang = ""
            if ":" in info and not info.startswith(":"):
                lang, explicit_path = info.split(":", 1)
            else:
                tokens = info.split()
                if tokens:
                    lang = tokens[0]
                for tok in tokens[1:]:
                    if "=" in tok:
                        k, v = tok.split("=", 1)
                        if k.lower() in ("file", "filename", "path"):
                            explicit_path = v
                    elif "." in tok or "/" in tok:
                        explicit_path = tok

            # Check first line inside code block for `# file: path/to/file.py`
            if not explicit_path:
                first_line, *rest = code.splitlines()
                m_inline = _INLINE_FILE_RE.match(first_line)
                if m_inline:
                    explicit_path = m_inline.group(1)
                    code = "\n".join(rest).lstrip("\r\n")

            rel = sanitize_rel_path(explicit_path) if explicit_path else None
            path = (
                _place_in_category_folder(rel, task)
                if rel
                else _default_path_for_task(task, lang=lang, index=idx)
            )
            files[path] = code + "\n"
        if files:
            return files

    # 3. Plain code output without fences
    path = _default_path_for_task(task)
    files[path] = raw + "\n"
    return files


def format_folder_tree(files: dict[str, str], root_name: str = "project") -> str:
    """Render a readable ASCII folder tree for README.md and terminal previews."""
    grouped: dict[str, list[str]] = {}
    root_files: list[str] = []
    for path in sorted(files):
        if "/" in path:
            folder, rest = path.split("/", 1)
            grouped.setdefault(folder, []).append(rest)
        else:
            root_files.append(path)

    lines = [f"{root_name}/"]
    for rf in root_files:
        lines.append(f"├── {rf}")
    folders = sorted(grouped)
    for fi, folder in enumerate(folders):
        is_last_folder = fi == len(folders) - 1
        branch = "└──" if is_last_folder else "├──"
        indent = "    " if is_last_folder else "│   "
        lines.append(f"{branch} {folder}/")
        items = grouped[folder]
        for ii, item in enumerate(items):
            sub_branch = "└──" if ii == len(items) - 1 else "├──"
            lines.append(f"{indent}{sub_branch} {item}")
    return "\n".join(lines)


def _build_quick_start_section(project_files: dict[str, str]) -> list[str]:
    """Generate practical How-to-Run instructions tailored to the files actually produced."""
    sql_files = [p for p in sorted(project_files) if p.startswith("sql/")]
    backend_files = [p for p in sorted(project_files) if p.startswith("backend/")]
    frontend_files = [p for p in sorted(project_files) if p.startswith("frontend/")]
    test_files = [p for p in sorted(project_files) if p.startswith("tests/")]

    lines = ["## How to Run", ""]
    if sql_files:
        lines += [
            "### 1. Database Setup (`sql/`)",
            "```bash",
            *(f"# Apply {p}" if not p.endswith(".sql") else f"sqlite3 app.db < {p}" for p in sql_files[:3]),
            "```",
            "",
        ]
    if backend_files:
        entry = next((p for p in backend_files if p.endswith(("main.py", "app.py"))), backend_files[0])
        module = entry[:-3].replace("/", ".") if entry.endswith(".py") else entry
        lines += [
            "### 2. Start Backend (`backend/`)",
            "```bash",
            "python3 -m venv .venv && source .venv/bin/activate",
            "pip install fastapi uvicorn pytest",
            f"uvicorn {module}:app --reload --port 8000" if entry.endswith(".py") else f"python3 {entry}",
            "```",
            "",
        ]
    if frontend_files:
        html = next((p for p in frontend_files if p.endswith(".html")), frontend_files[0])
        lines += [
            "### 3. Open Frontend (`frontend/`)",
            "```bash",
            f"# Open {html} in your browser or serve the frontend folder:",
            "python3 -m http.server 3000 --directory frontend",
            "```",
            "",
        ]
    if test_files:
        lines += [
            "### 4. Run Tests (`tests/`)",
            "```bash",
            "pytest tests/",
            "```",
            "",
        ]
    return lines


def extract_project_files(dep_manager: DependencyManager, include_readme: bool = True) -> dict[str, str]:
    """Build a complete {relative_path: code_content} map from all completed tasks."""
    completed = [
        t for t in dep_manager.tasks.values()
        if t.status == TaskLifecycleStatus.COMPLETED and (t.output or "").strip()
    ]
    if not completed:
        return {}

    project_files: dict[str, str] = {}
    task_file_map: list[tuple[MappedTask, list[str]]] = []

    for task in completed:
        extracted = extract_task_files(task)
        written: list[str] = []
        for path, content in extracted.items():
            final_path = path
            counter = 2
            while final_path in project_files:
                base, dot, ext = path.rpartition(".")
                final_path = f"{base}_{counter}.{ext}" if dot else f"{path}_{counter}"
                counter += 1
            project_files[final_path] = content
            written.append(final_path)
        task_file_map.append((task, written))

    if include_readme:
        tree = format_folder_tree({**project_files, "README.md": ""}, slugify(dep_manager.project_title))
        if "README.md" in project_files:
            # Append the exact generated folder tree to the agent-written README.md if not already present.
            if "## Project Structure" not in project_files["README.md"]:
                project_files["README.md"] = (
                    project_files["README.md"].rstrip()
                    + "\n\n## Project Structure\n\n```text\n"
                    + tree
                    + "\n```\n"
                )
        else:
            lines = [
                f"# {dep_manager.project_title}",
                "",
                dep_manager.summary or "Generated automatically by Team 7 Distributed Multi-Agent Platform.",
                "",
                "## Project Structure",
                "",
                "```text",
                tree,
                "```",
                "",
                *_build_quick_start_section(project_files),
                "## Generated Files",
                "",
            ]
            for task, paths in task_file_map:
                agent_note = f" *(agent: `{task.assigned_agent}`)*" if task.assigned_agent else ""
                files_str = ", ".join(f"`{p}`" for p in paths)
                lines.append(f"- **[{task.label}] {task.title}** (`{task.category.value}`){agent_note}: {files_str}")
            project_files["README.md"] = "\n".join(lines) + "\n"

    return project_files


def build_project_zip(files: dict[str, str], root_folder: str) -> bytes:
    """Package `files` into an in-memory ZIP archive under a single root folder."""
    if not files:
        raise ExportError("No completed task outputs available to package.", status_code=400)

    root = slugify(root_folder)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_path, content in sorted(files.items()):
            zf.writestr(f"{root}/{rel_path}", content.encode("utf-8"))
    return buf.getvalue()


def build_preview_html(files: dict[str, str], project_title: str = "Generated Project") -> dict:
    """Assemble a self-contained HTML preview document from generated project files.

    If `frontend/*.html` exists, any sibling CSS/JS files in `frontend/` are inlined
    into the HTML so it renders cleanly inside a sandboxed iframe without 404s.
    Otherwise returns a clean visual project overview page showing the folder tree
    and README/code summary.
    """
    if not files:
        empty_html = (
            "<!DOCTYPE html><html><body style='font-family:system-ui,sans-serif;background:#0f172a;"
            "color:#94a3b8;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;'>"
            "<div style='text-align:center'><h2>Önizlenecek çıktı yok</h2>"
            "<p>Görevler tamamlandığında canlı önizleme burada otomatik açılır.</p></div></body></html>"
        )
        return {
            "has_frontend": False,
            "entry_file": None,
            "project_title": project_title,
            "file_count": 0,
            "html": empty_html,
        }

    html_candidates = [
        p for p in sorted(files) if p.lower().endswith((".html", ".htm"))
    ]
    entry_file = next(
        (p for p in html_candidates if p.lower() in ("frontend/index.html", "index.html")),
        next((p for p in html_candidates if p.startswith("frontend/")), html_candidates[0] if html_candidates else None),
    )

    if entry_file:
        doc = files[entry_file]
        css_files = {p: files[p] for p in sorted(files) if p.lower().endswith(".css")}
        js_files = {
            p: files[p]
            for p in sorted(files)
            if p.lower().endswith(".js") and not p.startswith("tests/")
        }

        # Strip broken relative <link rel="stylesheet"> and <script src="..."> tags that match local files
        local_basenames = {p.split("/")[-1].lower() for p in (*css_files, *js_files)}

        def _strip_local_link(m: re.Match) -> str:
            href = (m.group(1) or "").split("?")[0].split("/")[-1].lower()
            return "" if href in local_basenames else m.group(0)

        def _strip_local_script(m: re.Match) -> str:
            src = (m.group(1) or "").split("?")[0].split("/")[-1].lower()
            return "" if src in local_basenames else m.group(0)

        doc = re.sub(
            r'<link[^>]+href=["\']([^"\']+\.css[^"\']*)["\'][^>]*>',
            _strip_local_link,
            doc,
            flags=re.IGNORECASE,
        )
        doc = re.sub(
            r'<script[^>]+src=["\']([^"\']+\.js[^"\']*)["\'][^>]*>\s*</script>',
            _strip_local_script,
            doc,
            flags=re.IGNORECASE,
        )

        # Ensure full HTML document wrapper if the model output only an HTML snippet
        if "<html" not in doc.lower():
            doc = (
                f"<!DOCTYPE html><html><head><meta charset='UTF-8'>"
                f"<meta name='viewport' content='width=device-width,initial-scale=1.0'>"
                f"<title>{html_lib.escape(project_title)}</title></head><body>\n{doc}\n</body></html>"
            )

        if css_files:
            css_bundle = "\n".join(f"/* {p} */\n{c}" for p, c in css_files.items())
            style_tag = f"\n<style>\n{css_bundle}\n</style>\n"
            if "</head>" in doc.lower():
                doc = re.sub(r"</head>", lambda _: style_tag + "</head>", doc, count=1, flags=re.IGNORECASE)
            else:
                doc = style_tag + doc

        if js_files:
            js_bundle = "\n".join(
        f"// {p}\n{c.replace('</script>', '<' + chr(92) + '/script>')}" for p, c in js_files.items()
            )
            script_tag = f"\n<script>\n{js_bundle}\n</script>\n"
            if "</body>" in doc.lower():
                doc = re.sub(r"</body>", lambda _: script_tag + "</body>", doc, count=1, flags=re.IGNORECASE)
            else:
                doc = doc + script_tag

        return {
            "has_frontend": True,
            "entry_file": entry_file,
            "project_title": project_title,
            "file_count": len(files),
            "html": doc,
        }

    # No HTML file generated (e.g. backend-only project): build a clean visual summary page.
    tree = html_lib.escape(format_folder_tree(files, slugify(project_title)))
    cards = []
    for path, content in sorted(files.items()):
        preview_snippet = html_lib.escape(content[:1200] + ("\n..." if len(content) > 1200 else ""))
        cards.append(
            f"<details style='background:#1e293b;border:1px solid #334155;border-radius:8px;padding:10px 14px;margin-bottom:10px;'>"
            f"<summary style='cursor:pointer;font-weight:600;color:#38bdf8;font-family:monospace;'>{html_lib.escape(path)} "
            f"<span style='color:#94a3b8;font-weight:400;'>({len(content.encode('utf-8'))} B)</span></summary>"
            f"<pre style='margin-top:10px;background:#090d16;padding:12px;border-radius:6px;overflow:auto;color:#e2e8f0;font-size:12px;'>"
            f"{preview_snippet}</pre></details>"
        )
    fallback_html = (
        "<!DOCTYPE html><html><head><meta charset='UTF-8'>"
        f"<title>{html_lib.escape(project_title)}</title></head>"
        "<body style='font-family:system-ui,sans-serif;background:#0f172a;color:#f8fafc;padding:24px;line-height:1.5;'>"
        f"<h2 style='margin-bottom:6px;'>📦 {html_lib.escape(project_title)}</h2>"
        "<p style='color:#94a3b8;font-size:13px;margin-bottom:16px;'>Bu planda HTML arayüz dosyası üretilmediği için proje dosyalarının özeti gösteriliyor.</p>"
        f"<pre style='background:#090d16;border:1px solid #334155;border-radius:8px;padding:14px;color:#34d399;font-size:12px;margin-bottom:18px;overflow:auto;'>{tree}</pre>"
        + "".join(cards)
        + "</body></html>"
    )
    return {
        "has_frontend": False,
        "entry_file": None,
        "project_title": project_title,
        "file_count": len(files),
        "html": fallback_html,
    }


async def publish_to_github(
    files: dict[str, str],
    *,
    token: str,
    repo_name: str,
    owner: str | None = None,
    branch: str = "main",
    private: bool = True,
    description: str = "",
    commit_message: str = "Add generated project files from Team 7 agents",
    api_base: str = GITHUB_API_URL,
    transport: httpx.AsyncBaseTransport | None = None,
) -> GitHubPublishResult:
    """Create (if needed) a repository on GitHub and push every generated file via REST API."""
    if not token or not token.strip():
        raise ExportError(
            "GitHub token is required (set GITHUB_TOKEN env var or pass `token` in the request).",
            status_code=400,
        )
    if not files:
        raise ExportError("No completed task outputs available to publish.", status_code=400)

    safe_repo = slugify(repo_name)
    headers = {
        "Authorization": f"Bearer {token.strip()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Team7-Distributed-Agents",
    }

    async with httpx.AsyncClient(
        base_url=api_base.rstrip("/"),
        headers=headers,
        transport=transport,
        timeout=30.0,
    ) as client:
        # 1. Resolve authenticated GitHub account if owner wasn't explicitly specified
        resolved_owner = (owner or "").strip()
        if not resolved_owner:
            me_resp = await client.get("/user")
            if me_resp.status_code == 401:
                raise ExportError("GitHub token is invalid or expired (401 Unauthorized).", status_code=401)
            if me_resp.status_code != 200:
                raise ExportError(
                    f"Could not read GitHub account info: HTTP {me_resp.status_code}", status_code=502
                )
            resolved_owner = me_resp.json().get("login", "").strip()
            if not resolved_owner:
                raise ExportError("GitHub /user response did not include a login name.", status_code=502)

        # 2. Ensure target repository exists (create if missing)
        created_repo = False
        repo_resp = await client.get(f"/repos/{resolved_owner}/{safe_repo}")
        if repo_resp.status_code == 404:
            create_resp = await client.post(
                "/user/repos",
                json={
                    "name": safe_repo,
                    "description": (description or f"Generated by Team 7 Agents: {safe_repo}")[:350],
                    "private": private,
                    "auto_init": True,
                },
            )
            if create_resp.status_code not in (200, 201):
                detail = ""
                try:
                    detail = create_resp.json().get("message", "")
                except Exception:
                    detail = create_resp.text[:200]
                raise ExportError(
                    f"Failed to create GitHub repo '{resolved_owner}/{safe_repo}': HTTP {create_resp.status_code} {detail}".strip(),
                    status_code=502,
                )
            created_repo = True
            repo_data = create_resp.json()
            branch = branch or repo_data.get("default_branch", "main")
        elif repo_resp.status_code == 200:
            repo_data = repo_resp.json()
            branch = branch or repo_data.get("default_branch", "main")
        elif repo_resp.status_code == 401:
            raise ExportError("GitHub token is invalid or lacks repo permissions (401).", status_code=401)
        else:
            raise ExportError(
                f"Failed to check GitHub repo '{resolved_owner}/{safe_repo}': HTTP {repo_resp.status_code}",
                status_code=502,
            )

        repo_url = repo_data.get("html_url") or f"https://github.com/{resolved_owner}/{safe_repo}"

        # 3. Upload each file using GitHub Contents API (create or update cleanly via SHA)
        uploaded: list[str] = []
        for rel_path, content in sorted(files.items()):
            existing_sha: str | None = None
            get_resp = await client.get(
                f"/repos/{resolved_owner}/{safe_repo}/contents/{rel_path}",
                params={"ref": branch},
            )
            if get_resp.status_code == 200:
                existing_sha = get_resp.json().get("sha")

            body: dict = {
                "message": f"{commit_message} ({rel_path})",
                "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                "branch": branch,
            }
            if existing_sha:
                body["sha"] = existing_sha

            put_resp = await client.put(
                f"/repos/{resolved_owner}/{safe_repo}/contents/{rel_path}",
                json=body,
            )
            if put_resp.status_code not in (200, 201):
                detail = ""
                try:
                    detail = put_resp.json().get("message", "")
                except Exception:
                    detail = put_resp.text[:200]
                raise ExportError(
                    f"Failed to upload '{rel_path}' to GitHub: HTTP {put_resp.status_code} {detail}".strip(),
                    status_code=502,
                )
            uploaded.append(rel_path)

    return GitHubPublishResult(
        owner=resolved_owner,
        repo=safe_repo,
        branch=branch,
        repo_url=repo_url,
        created_repo=created_repo,
        files_uploaded=uploaded,
    )
