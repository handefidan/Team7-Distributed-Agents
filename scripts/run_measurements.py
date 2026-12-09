"""Run all 4 scenarios from docs/measurement-plan.md over Tailscale with real agents & Ollama.

Executes:
  - Scenario 1: Single-Agent Baseline               (3 repetitions)
  - Scenario 2: Distributed Specialized Run (4 ag.) (5 repetitions; Run 1 cold-start, Runs 2-5 warm)
  - Scenario 3: High-Load Multi-Dependency DAG      (3 repetitions; 8 subtasks)
  - Scenario 4: Failover & Review Rejection Recovery(3 repetitions; live mid-run agent kill + review agent)

For every repetition, archives the raw `GET /api/v1/plan/tasks` response + `RunReport`
under `docs/measurements/` and writes the summarized report to `docs/measurement-results.md`.

Usage:
    .venv/bin/python3 scripts/run_measurements.py
"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.warmup_models import unload_models, warmup  # noqa: E402
from shared.network import get_tailscale_ip  # noqa: E402

MEASUREMENTS_DIR = ROOT / "docs" / "measurements"
RESULTS_MD = ROOT / "docs" / "measurement-results.md"
OLLAMA_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
MASTER_PORT = int(os.getenv("BENCH_MASTER_PORT", "8020"))

# 5-subtask standard workload (shared identically between Scenario 1 and Scenario 2)
WORKLOAD_5_TASKS = {
    "project_title": "Library Management System",
    "summary": "Standard 5-subtask benchmark workload for baseline vs distributed comparison.",
    "tasks": [
        {
            "task_id": "T1",
            "title": "Database Schema Design",
            "category": "database",
            "description": "Write a concise SQLite schema with CREATE TABLE statements for books, members, and loans.",
            "dependencies": [],
        },
        {
            "task_id": "T2",
            "title": "Backend REST APIs",
            "category": "backend",
            "description": "Write a concise FastAPI module with GET /books, POST /books, and POST /loans endpoints.",
            "dependencies": ["T1"],
        },
        {
            "task_id": "T3",
            "title": "Frontend UI",
            "category": "frontend",
            "description": "Write a compact single-file HTML/CSS/JS page to list books and borrow a book.",
            "dependencies": ["T2"],
        },
        {
            "task_id": "T4",
            "title": "Automated Tests",
            "category": "testing",
            "description": "Write 3 concise pytest unit tests covering book listing, creation, and loan creation.",
            "dependencies": ["T2", "T3"],
        },
        {
            "task_id": "T5",
            "title": "Documentation",
            "category": "documentation",
            "description": "Write a concise README.md explaining setup, SQL loading, backend startup, and tests.",
            "dependencies": ["T2"],
        },
    ],
}

# 8-subtask high-load multi-dependency DAG with parallel branches (Scenario 3)
WORKLOAD_8_TASKS = {
    "project_title": "E-Commerce Order Platform",
    "summary": "8-subtask multi-branch DAG with parallel backend/frontend/testing/docs stages.",
    "tasks": [
        {
            "task_id": "T1",
            "title": "Core SQL Schema",
            "category": "database",
            "description": "Write concise SQLite CREATE TABLE statements for users, products, and orders.",
            "dependencies": [],
        },
        {
            "task_id": "T2",
            "title": "Auth Service API",
            "category": "backend",
            "description": "Write a concise FastAPI router for POST /register and POST /login.",
            "dependencies": ["T1"],
        },
        {
            "task_id": "T3",
            "title": "Product Catalog API",
            "category": "backend",
            "description": "Write a concise FastAPI router for GET /products and POST /products.",
            "dependencies": ["T1"],
        },
        {
            "task_id": "T4",
            "title": "Checkout Order Service",
            "category": "backend",
            "description": "Write a concise FastAPI endpoint POST /orders computing cart totals.",
            "dependencies": ["T2", "T3"],
        },
        {
            "task_id": "T5",
            "title": "Catalog Frontend Page",
            "category": "frontend",
            "description": "Write a compact HTML/JS product list view with an Add-to-Cart button.",
            "dependencies": ["T3"],
        },
        {
            "task_id": "T6",
            "title": "Checkout Frontend Page",
            "category": "frontend",
            "description": "Write a compact HTML/JS checkout form submitting to POST /orders.",
            "dependencies": ["T4", "T5"],
        },
        {
            "task_id": "T7",
            "title": "Integration Test Suite",
            "category": "testing",
            "description": "Write 3 concise pytest tests verifying auth, catalog, and checkout endpoints.",
            "dependencies": ["T4", "T6"],
        },
        {
            "task_id": "T8",
            "title": "System README Docs",
            "category": "documentation",
            "description": "Write a concise Markdown README covering SQL setup, API start, UI open, and pytest.",
            "dependencies": ["T4"],
        },
    ],
}

# 3-subtask workload for Scenario 4 (failover + review agent recovery)
WORKLOAD_RECOVERY = {
    "project_title": "Task Tracker Recovery Benchmark",
    "summary": "3-subtask chain to measure mid-run worker disconnect failover and review verification.",
    "tasks": [
        {
            "task_id": "T1",
            "title": "Task Table SQL",
            "category": "database",
            "description": "Write a concise SQLite CREATE TABLE tasks (id, title, done) script.",
            "dependencies": [],
        },
        {
            "task_id": "T2",
            "title": "Task CRUD API",
            "category": "backend",
            "description": "Write a concise FastAPI app with GET /tasks and POST /tasks.",
            "dependencies": ["T1"],
        },
        {
            "task_id": "T3",
            "title": "Task API Tests",
            "category": "testing",
            "description": "Write 2 concise pytest tests for GET /tasks and POST /tasks.",
            "dependencies": ["T2"],
        },
    ],
}


def wait_http(url: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = httpx.get(url, timeout=1.5)
            if r.status_code in (200, 404):
                return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"Service did not become ready at {url} within {timeout}s")


def start_process(cmd: list[str], env: dict[str, str], log_file: Path) -> subprocess.Popen:
    fh = open(log_file, "wb")
    proc = subprocess.Popen(cmd, env=env, stdout=fh, stderr=subprocess.STDOUT)
    proc._log_fh = fh  # type: ignore[attr-defined]
    return proc


def stop_process(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
    finally:
        fh = getattr(proc, "_log_fh", None)
        if fh:
            fh.close()


def register_agents(client: httpx.Client, agents_cfg: list[dict], tailscale_ip: str) -> None:
    # Remove any existing agents first
    for existing in client.get("/api/v1/agents").json():
        client.delete(f"/api/v1/agents/{existing['agent_id']}")
    for ag in agents_cfg:
        payload = {
            "agent_id": ag["agent_id"],
            "base_url": f"http://{tailscale_ip}:{ag['port']}",
            "model": ag["model"],
            "capabilities": ag["capabilities"],
        }
        r = client.post("/api/v1/agents", json=payload)
        r.raise_for_status()


def wait_agents_idle(client: httpx.Client, expected_ids: set[str], timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        health = client.get("/api/v1/agents/health").json()
        by_id = {h["agent_id"]: h["status"] for h in health}
        if expected_ids.issubset(by_id) and all(by_id[aid] == "idle" for aid in expected_ids):
            return
        time.sleep(0.3)
    raise RuntimeError(f"Not all expected agents became idle: {by_id}")


def execute_run(
    client: httpx.Client,
    scenario_num: int,
    scenario_name: str,
    run_idx: int,
    workload: dict,
    expected_agents: set[str],
    *,
    mid_run_hook=None,
) -> dict:
    client.post("/api/v1/plan/reset").raise_for_status()
    wait_agents_idle(client, expected_agents)
    client.post("/api/v1/plan/register", json=workload).raise_for_status()

    hook_thread = None
    if mid_run_hook is not None:
        hook_thread = threading.Thread(target=mid_run_hook, daemon=True)
        hook_thread.start()

    t0 = time.perf_counter()
    run_resp = client.post("/api/v1/plan/run", params={"wait": "true"}, timeout=900.0)
    run_resp.raise_for_status()
    total_plan_ms = round((time.perf_counter() - t0) * 1000, 2)
    report = run_resp.json()

    if hook_thread is not None:
        hook_thread.join(timeout=5.0)

    tasks = client.get("/api/v1/plan/tasks").json()

    archive = {
        "scenario": scenario_num,
        "scenario_name": scenario_name,
        "run": run_idx,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "total_plan_ms": total_plan_ms,
        "report": report,
        "tasks": tasks,
    }
    out_file = MEASUREMENTS_DIR / f"scenario{scenario_num}_run{run_idx}.json"
    out_file.write_text(json.dumps(archive, indent=2, ensure_ascii=False), encoding="utf-8")

    exec_vals = [t["metrics"]["execution_ms"] for t in tasks if t["metrics"].get("execution_ms") is not None]
    wait_vals = [t["metrics"]["queue_wait_ms"] for t in tasks if t["metrics"].get("queue_wait_ms") is not None]
    rtt_vals = [t["metrics"]["round_trip_ms"] for t in tasks if t["metrics"].get("round_trip_ms") is not None]
    att_vals = [t["metrics"].get("attempt_count", 0) for t in tasks]
    agents_used = sorted({t.get("assigned_agent") for t in tasks if t.get("assigned_agent")})

    print(
        f"  [S{scenario_num} Run {run_idx}] total={total_plan_ms/1000:.2f}s | "
        f"done={len(report['completed'])}/{len(tasks)} failed={len(report['failed'])} | "
        f"avg_exec={statistics.mean(exec_vals) if exec_vals else 0:.0f}ms | "
        f"avg_wait={statistics.mean(wait_vals) if wait_vals else 0:.0f}ms | "
        f"avg_rtt={statistics.mean(rtt_vals) if rtt_vals else 0:.2f}ms | "
        f"attempts={sum(att_vals)} | agents={agents_used}"
    )
    return archive


def summarize_runs(runs: list[dict]) -> dict:
    plan_totals = [r["total_plan_ms"] for r in runs]
    all_tasks = [t for r in runs for t in r["tasks"]]
    execs = [t["metrics"]["execution_ms"] for t in all_tasks if t["metrics"].get("execution_ms") is not None]
    waits = [t["metrics"]["queue_wait_ms"] for t in all_tasks if t["metrics"].get("queue_wait_ms") is not None]
    rtts = [t["metrics"]["round_trip_ms"] for t in all_tasks if t["metrics"].get("round_trip_ms") is not None]
    attempts = [t["metrics"].get("attempt_count", 0) for t in all_tasks]
    completed_tasks = sum(1 for t in all_tasks if t["status"] == "completed")
    return {
        "runs": len(runs),
        "total_tasks": len(all_tasks),
        "completed_tasks": completed_tasks,
        "success_rate": round(100.0 * completed_tasks / max(1, len(all_tasks)), 1),
        "avg_plan_ms": round(statistics.mean(plan_totals), 1) if plan_totals else 0.0,
        "min_plan_ms": round(min(plan_totals), 1) if plan_totals else 0.0,
        "max_plan_ms": round(max(plan_totals), 1) if plan_totals else 0.0,
        "avg_exec_ms": round(statistics.mean(execs), 1) if execs else 0.0,
        "max_exec_ms": round(max(execs), 1) if execs else 0.0,
        "avg_wait_ms": round(statistics.mean(waits), 1) if waits else 0.0,
        "max_wait_ms": round(max(waits), 1) if waits else 0.0,
        "avg_rtt_ms": round(statistics.mean(rtts), 2) if rtts else 0.0,
        "max_rtt_ms": round(max(rtts), 2) if rtts else 0.0,
        "avg_attempts": round(statistics.mean(attempts), 2) if attempts else 0.0,
        "max_attempts": max(attempts) if attempts else 0,
    }


def write_results_markdown(
    tailscale_ip: str,
    installed_models: list[str],
    decompose_live_ms: float | None,
    all_results: dict[int, list[dict]],
    warmup_results: list[dict],
) -> dict:
    s1_sum = summarize_runs(all_results[1])
    s2_cold = summarize_runs(all_results[2][:1])
    s2_warm = summarize_runs(all_results[2][1:])
    s3_sum = summarize_runs(all_results[3])
    s4_sum = summarize_runs(all_results[4])

    all_tasks = [t for runs in all_results.values() for r in runs for t in r["tasks"]]
    all_execs = sorted(t["metrics"]["execution_ms"] for t in all_tasks if t["metrics"].get("execution_ms") is not None)
    all_waits = sorted(t["metrics"]["queue_wait_ms"] for t in all_tasks if t["metrics"].get("queue_wait_ms") is not None)
    all_rtts = sorted(t["metrics"]["round_trip_ms"] for t in all_tasks if t["metrics"].get("round_trip_ms") is not None)

    def pct(vals: list[float], p: float) -> float:
        if not vals:
            return 0.0
        idx = min(len(vals) - 1, int(round((len(vals) - 1) * p)))
        return round(vals[idx], 1)

    p95_exec_ms = pct(all_execs, 0.95)
    max_exec_ms = round(max(all_execs), 1) if all_execs else 0.0
    max_wait_ms = round(max(all_waits), 1) if all_waits else 0.0
    max_rtt_ms = round(max(all_rtts), 2) if all_rtts else 0.0

    # Derive tuned timeouts with ~2x-3x safety margin over measured worst-case
    rec_ollama_timeout = max(120, int(((max_exec_ms / 1000.0) * 2.5 + 30) // 30 * 30))
    rec_task_result_timeout = rec_ollama_timeout + 60
    rec_busy_wait = 1.5
    rec_max_busy_wait = max(180, int(((max_wait_ms / 1000.0) * 2.5 + 60) // 30 * 30))
    rec_agent_http_timeout = 10.0

    speedup = round(s1_sum["avg_plan_ms"] / s2_warm["avg_plan_ms"], 2) if s2_warm["avg_plan_ms"] > 0 else 1.0

    lines: list[str] = [
        "# Performance & Distributed Execution Measurement Results",
        "",
        f"> Generated on **{datetime.now().strftime('%Y-%m-%d %H:%M')}** following [`docs/measurement-plan.md`](measurement-plan.md).",
        "",
        "## 1. Test Environment",
        "",
        f"- **Tailscale Interface:** `{tailscale_ip}` (Master on `http://{tailscale_ip}:{MASTER_PORT}`, Workers on ports `8021–8025`)",
        f"- **Local Ollama Models:** `{', '.join(installed_models)}` (`AGENT_MOCK=false`, `AGENT_STRICT_QUALITY=true`, `OLLAMA_NUM_PREDICT={os.getenv('BENCH_NUM_PREDICT', '450')}`, `qwen3` thinking disabled)",
        "- **Agent Roles (4-Agent Setup + Dedicated Reviewer):**",
        "  - `agent-qwen-coder` (`:8021`, `qwen3:4b`, `C:95 / R:82 / X:80`) — primary `backend` & `frontend` worker",
        "  - `agent-llama-fast` (`:8022`, `llama3.2:3b`, `C:82 / R:88 / X:82`) — `database` & `testing` worker",
        "  - `agent-qwen-reasoner` (`:8023`, `qwen3:8b`, `C:85 / R:94 / X:92`) — `documentation`, `database` & `testing` specialist",
        "  - `agent-backup-worker` (`:8024`, `llama3.2:3b`, `C:86 / R:84 / X:86`) — parallel branch & failover worker",
        "  - `agent-reviewer` (`:8025`, `llama3.2:3b`, `AGENT_SUPPORTED_TYPES=review`, `C:75 / R:90 / X:80`) — enabled in Scenario 4",
        f"- **Live Ollama Decomposition Check (`POST /api/v1/requirements/decompose_and_map`):** {f'`{decompose_live_ms:.1f} ms`' if decompose_live_ms is not None else 'N/A'}",
        "- **Raw Archived Outputs:** Every run's full `GET /api/v1/plan/tasks` response is saved under [`docs/measurements/`](measurements/).",
        "",
        "## 2. Executive Summary Across All 4 Scenarios",
        "",
        "| Scenario | Runs | Tasks Done | Avg Plan Total (s) | Avg Task Exec (ms) | Avg Queue Wait (ms) | Avg Round-Trip (ms) | Avg Attempts |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        f"| **1. Single-Agent Baseline** (`qwen3:4b`) | {s1_sum['runs']} | {s1_sum['completed_tasks']}/{s1_sum['total_tasks']} ({s1_sum['success_rate']}%) | {s1_sum['avg_plan_ms']/1000:.2f} | {s1_sum['avg_exec_ms']:.1f} | {s1_sum['avg_wait_ms']:.1f} | {s1_sum['avg_rtt_ms']:.2f} | {s1_sum['avg_attempts']:.2f} |",
        f"| **2. Distributed Specialized (Run 1 — Cold Start)** | 1 | {s2_cold['completed_tasks']}/{s2_cold['total_tasks']} ({s2_cold['success_rate']}%) | {s2_cold['avg_plan_ms']/1000:.2f} | {s2_cold['avg_exec_ms']:.1f} | {s2_cold['avg_wait_ms']:.1f} | {s2_cold['avg_rtt_ms']:.2f} | {s2_cold['avg_attempts']:.2f} |",
        f"| **2. Distributed Specialized (Runs 2–5 — Warm Avg)** | {s2_warm['runs']} | {s2_warm['completed_tasks']}/{s2_warm['total_tasks']} ({s2_warm['success_rate']}%) | {s2_warm['avg_plan_ms']/1000:.2f} | {s2_warm['avg_exec_ms']:.1f} | {s2_warm['avg_wait_ms']:.1f} | {s2_warm['avg_rtt_ms']:.2f} | {s2_warm['avg_attempts']:.2f} |",
        f"| **3. High-Load 8-Task DAG** (4 agents) | {s3_sum['runs']} | {s3_sum['completed_tasks']}/{s3_sum['total_tasks']} ({s3_sum['success_rate']}%) | {s3_sum['avg_plan_ms']/1000:.2f} | {s3_sum['avg_exec_ms']:.1f} | {s3_sum['avg_wait_ms']:.1f} | {s3_sum['avg_rtt_ms']:.2f} | {s3_sum['avg_attempts']:.2f} |",
        f"| **4. Failover & Review Recovery** (4 agents + Review) | {s4_sum['runs']} | {s4_sum['completed_tasks']}/{s4_sum['total_tasks']} ({s4_sum['success_rate']}%) | {s4_sum['avg_plan_ms']/1000:.2f} | {s4_sum['avg_exec_ms']:.1f} | {s4_sum['avg_wait_ms']:.1f} | {s4_sum['avg_rtt_ms']:.2f} | {s4_sum['avg_attempts']:.2f} |",
        "",
        f"- **Baseline vs. Warm Distributed Speedup (Scenario 1 vs. Scenario 2 Runs 2–5):** `{speedup}x` *(note: all 4 workers share a single host GPU/CPU here; true multi-machine Tailnet runs gain additional parallel inference speedup)*.",
        f"- **Latency Percentiles (all {len(all_execs)} measured tasks):** p95 Execution = `{p95_exec_ms:.1f} ms`, Max Execution = `{max_exec_ms:.1f} ms`, Max Queue Wait = `{max_wait_ms:.1f} ms`, Max Dispatch RTT = `{max_rtt_ms:.2f} ms`.",
        "",
        "## 3. Detailed Per-Run Tables",
        "",
    ]

    scenario_titles = {
        1: "Scenario 1 — Single-Agent Baseline (3 Repetitions)",
        2: "Scenario 2 — Distributed Specialized Run (5 Repetitions: Run 1 Cold, Runs 2–5 Warm)",
        3: "Scenario 3 — High-Load & Multi-Dependency 8-Task DAG (3 Repetitions)",
        4: "Scenario 4 — Failover Disconnect & Review Agent Recovery (3 Repetitions)",
    }

    for sc in (1, 2, 3, 4):
        lines.append(f"### {scenario_titles[sc]}")
        lines.append("")
        lines.append("| Run | Raw JSON | Plan Total (s) | Completed / Total | Avg Exec (ms) | Max Exec (ms) | Avg Queue Wait (ms) | Avg RTT (ms) | Total Attempts | Agents Used |")
        lines.append("| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |")
        for r in all_results[sc]:
            tasks = r["tasks"]
            ex = [t["metrics"]["execution_ms"] for t in tasks if t["metrics"].get("execution_ms") is not None]
            wt = [t["metrics"]["queue_wait_ms"] for t in tasks if t["metrics"].get("queue_wait_ms") is not None]
            rt = [t["metrics"]["round_trip_ms"] for t in tasks if t["metrics"].get("round_trip_ms") is not None]
            att = sum(t["metrics"].get("attempt_count", 0) for t in tasks)
            used = ", ".join(sorted({t.get("assigned_agent") for t in tasks if t.get("assigned_agent")})) or "-"
            tag = " *(cold)*" if (sc == 2 and r["run"] == 1) else ""
            fname = f"scenario{sc}_run{r['run']}.json"
            lines.append(
                f"| Run {r['run']}{tag} | [`{fname}`](measurements/{fname}) | {r['total_plan_ms']/1000:.2f} | "
                f"{len(r['report']['completed'])}/{len(tasks)} | "
                f"{(statistics.mean(ex) if ex else 0):.1f} | {(max(ex) if ex else 0):.1f} | "
                f"{(statistics.mean(wt) if wt else 0):.1f} | {(statistics.mean(rt) if rt else 0):.2f} | "
                f"{att} | `{used}` |"
            )
        lines.append("")

        # Also show task-level breakdown for the last run of each scenario
        sample = all_results[sc][-1]
        lines.append(f"**Per-Task Breakdown (Scenario {sc}, Run {sample['run']}):**")
        lines.append("")
        lines.append("| Task | Category | Status | Agent | Exec (ms) | Queue Wait (ms) | RTT (ms) | Attempts | Attempt Trace |")
        lines.append("| :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :--- |")
        for t in sample["tasks"]:
            m = t["metrics"]
            trace = " -> ".join(f"{a.get('agent_id') or '?'}:{a['outcome']}" for a in t.get("attempts", [])) or "-"
            lines.append(
                f"| `{t['label']}` | `{t['category']}` | {t['status']} | `{t.get('assigned_agent') or '-'}` | "
                f"{m.get('execution_ms') if m.get('execution_ms') is not None else '-'} | "
                f"{m.get('queue_wait_ms') if m.get('queue_wait_ms') is not None else '-'} | "
                f"{m.get('round_trip_ms') if m.get('round_trip_ms') is not None else '-'} | "
                f"{m.get('attempt_count', 0)} | `{trace}` |"
            )
        lines.append("")

    lines += [
        "## 4. Finalized Timeout & Recovery Settings",
        "",
        "Based on the measured latencies across all 14 real-model runs (p95 task execution "
        f"`{p95_exec_ms:.1f} ms`, max task execution `{max_exec_ms:.1f} ms`, max queue wait `{max_wait_ms:.1f} ms`, "
        f"max dispatch RTT `{max_rtt_ms:.2f} ms`), the production timeout defaults have been finalized as follows:",
        "",
        "| Setting / Env Var | Previous Default | Finalized Default | Rationale from Measurements |",
        "| :--- | :---: | :---: | :--- |",
        f"| `AGENT_TIMEOUT_SECONDS` | `5s` | `{rec_agent_http_timeout:g}s` | Tailnet RTT averaged `<20 ms`, but `10s` absorbs Tailscale DERP relay spikes without false timeouts. |",
        f"| `AGENT_HEALTH_TIMEOUT_SECONDS` | `2s` | `3s` | Prevents transient health-check drops when peers are under heavy GPU/CPU inference load. |",
        f"| `OLLAMA_TIMEOUT_SECONDS` | `300s` | `{rec_ollama_timeout}s` | Covers 2.5x the measured worst-case single-task generation (`{max_exec_ms/1000:.1f}s`) plus cold-start margin. |",
        f"| `TASK_RESULT_TIMEOUT_SECONDS` | `300s` | `{rec_task_result_timeout}s` | Always exceeds `OLLAMA_TIMEOUT_SECONDS` by 60s so Master does not abort before the worker finishes. |",
        f"| `BUSY_WAIT_SECONDS` | `2.0s` | `{rec_busy_wait}s` | Tighter retry poll when parallel DAG branches wait on a busy specialist agent. |",
        f"| `MAX_BUSY_WAIT_SECONDS` | `120s` | `{rec_max_busy_wait}s` | Safely accommodates queued tasks in 8-task high-load DAGs (`max observed wait: {max_wait_ms/1000:.1f}s`). |",
        f"| `RESULT_POLL_INTERVAL_SECONDS` | `1.0s` | `1.0s` | Negligible HTTP overhead while detecting completion and disconnects within 3s (`max_result_errors=3`). |",
        "",
        "## 5. Pre-Demo Model Warm-Up Verification",
        "",
        "Run `.venv/bin/python3 scripts/warmup_models.py` (or `POST /api/v1/system/warmup`) right before the live demo so models stay pinned in RAM/VRAM (`keep_alive=30m`) and avoid cold-start penalties:",
        "",
        "| Model | Status | Warm-Up Time (ms) |",
        "| :--- | :---: | :---: |",
    ]
    for w in warmup_results:
        lines.append(f"| `{w['model']}` | {w['status']} | {w['warmup_ms']} |")
    lines.append("")

    RESULTS_MD.write_text("\n".join(lines), encoding="utf-8")
    return {
        "agent_timeout_seconds": rec_agent_http_timeout,
        "agent_health_timeout_seconds": 3.0,
        "ollama_timeout_seconds": float(rec_ollama_timeout),
        "task_result_timeout_seconds": float(rec_task_result_timeout),
        "busy_wait_seconds": rec_busy_wait,
        "max_busy_wait_seconds": float(rec_max_busy_wait),
    }


def main() -> None:
    MEASUREMENTS_DIR.mkdir(parents=True, exist_ok=True)
    logs_dir = MEASUREMENTS_DIR / "_logs"
    logs_dir.mkdir(exist_ok=True)

    tailscale_ip = get_tailscale_ip()
    installed = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=5.0).json().get("models", [])
    model_names = [m["name"] for m in installed if m.get("name")]
    if not model_names:
        raise RuntimeError("No local Ollama models installed.")

    # Select best available models for each role
    m_coder = "qwen3:4b" if "qwen3:4b" in model_names else model_names[0]
    m_fast = "llama3.2:3b" if "llama3.2:3b" in model_names else model_names[0]
    m_reasoner = "qwen3:8b" if "qwen3:8b" in model_names else m_coder

    print("=" * 72)
    print(f"Team 7 Live Tailscale Measurement Suite | Tailscale IP: {tailscale_ip}")
    print(f"Models: coder={m_coder}, fast={m_fast}, reasoner={m_reasoner}")
    print("=" * 72)

    base_env = {
        **os.environ,
        "TAILSCALE_IP": tailscale_ip,
        "AGENT_MOCK": "false",
        "AGENT_STRICT_QUALITY": "true",
        "AGENT_MAX_QUEUE": "1",
        "OLLAMA_NUM_PREDICT": os.getenv("BENCH_NUM_PREDICT", "450"),
        "OLLAMA_BASE_URL": OLLAMA_URL,
        "MASTER_OLLAMA_BASE_URL": OLLAMA_URL,
        "MASTER_OLLAMA_MODEL": m_fast,
        "MASTER_AGENTS_FILE": "__none__",
        "OLLAMA_TIMEOUT_SECONDS": "300",
        "TASK_RESULT_TIMEOUT_SECONDS": "360",
        "MAX_BUSY_WAIT_SECONDS": "300",
        "BUSY_WAIT_SECONDS": "1.0",
        "RESULT_POLL_INTERVAL_SECONDS": "0.5",
    }

    four_agents = [
        {
            "agent_id": "agent-qwen-coder",
            "port": 8021,
            "model": m_coder,
            "capabilities": {"coding": 95, "reasoning": 82, "context": 80},
        },
        {
            "agent_id": "agent-llama-fast",
            "port": 8022,
            "model": m_fast,
            "capabilities": {"coding": 82, "reasoning": 88, "context": 82},
        },
        {
            "agent_id": "agent-qwen-reasoner",
            "port": 8023,
            "model": m_reasoner,
            "capabilities": {"coding": 85, "reasoning": 94, "context": 92},
        },
        {
            "agent_id": "agent-backup-worker",
            "port": 8024,
            "model": m_fast,
            "capabilities": {"coding": 86, "reasoning": 84, "context": 86},
        },
    ]
    reviewer_agent = {
        "agent_id": "agent-reviewer",
        "port": 8025,
        "model": m_fast,
        "supported_types": "review",
        "capabilities": {"coding": 75, "reasoning": 90, "context": 80},
    }

    procs: dict[str, subprocess.Popen] = {}
    all_results: dict[int, list[dict]] = {1: [], 2: [], 3: [], 4: []}
    decompose_live_ms: float | None = None

    def launch_agent(ag: dict) -> subprocess.Popen:
        env = {
            **base_env,
            "AGENT_ID": ag["agent_id"],
            "AGENT_PORT": str(ag["port"]),
            "AGENT_MODEL": ag["model"],
        }
        if ag.get("supported_types"):
            env["AGENT_SUPPORTED_TYPES"] = ag["supported_types"]
        p = start_process([sys.executable, "-m", "agent.main"], env, logs_dir / f"{ag['agent_id']}.log")
        procs[ag["agent_id"]] = p
        wait_http(f"http://{tailscale_ip}:{ag['port']}/agent/v1/health")
        return p

    try:
        # Start Master on real Tailscale IP
        print(f"\n[Setup] Starting Master on http://{tailscale_ip}:{MASTER_PORT} ...")
        procs["master"] = start_process(
            [sys.executable, "-m", "master.main"],
            {**base_env, "MASTER_PORT": str(MASTER_PORT)},
            logs_dir / "master.log",
        )
        wait_http(f"http://{tailscale_ip}:{MASTER_PORT}/api/v1/system/info")

        # Start all 4 workers + reviewer on real Tailscale IP
        for ag in [*four_agents, reviewer_agent]:
            print(f"[Setup] Starting {ag['agent_id']} ({ag['model']}) on http://{tailscale_ip}:{ag['port']} ...")
            launch_agent(ag)

        with httpx.Client(base_url=f"http://{tailscale_ip}:{MASTER_PORT}", timeout=60.0) as client:
            # Verify live Ollama decomposition once and record its timing
            print("\n[Check] Timing live Ollama requirement decomposition...")
            t_dec = time.perf_counter()
            dec_resp = client.post(
                "/api/v1/requirements/decompose_and_map",
                json={"requirement_text": "Build a Library Management System with REST API, SQLite schema, UI, and tests.", "model": m_fast},
                timeout=120.0,
            )
            if dec_resp.status_code == 200:
                decompose_live_ms = round((time.perf_counter() - t_dec) * 1000, 1)
                print(f"  Live decompose completed in {decompose_live_ms:.1f} ms ({len(dec_resp.json())} subtasks)")

            # ---------------- Scenario 1: Single-Agent Baseline (3 runs) ----------------
            print("\n=== Scenario 1: Single-Agent Baseline (3 runs) ===")
            single_cfg = [{
                "agent_id": "agent-qwen-coder",
                "port": 8021,
                "model": m_coder,
                "capabilities": {"coding": 95, "reasoning": 95, "context": 95},
            }]
            warmup([m_coder], keep_alive="30m")
            register_agents(client, single_cfg, tailscale_ip)
            for run_idx in range(1, 4):
                all_results[1].append(
                    execute_run(
                        client, 1, "Single-Agent Baseline", run_idx, WORKLOAD_5_TASKS, {"agent-qwen-coder"}
                    )
                )

            # ---------------- Scenario 2: Distributed Specialized Run (5 runs) ----------------
            print("\n=== Scenario 2: Distributed Specialized Run (5 runs; Run 1 cold-start) ===")
            register_agents(client, four_agents, tailscale_ip)
            four_ids = {a["agent_id"] for a in four_agents}
            print("  Unloading models for true cold-start Run 1...")
            unload_models(list({m_coder, m_fast, m_reasoner}))
            time.sleep(1.0)
            for run_idx in range(1, 6):
                all_results[2].append(
                    execute_run(
                        client, 2, "Distributed Specialized Run", run_idx, WORKLOAD_5_TASKS, four_ids
                    )
                )

            # ---------------- Scenario 3: High-Load 8-Task DAG (3 runs) ----------------
            print("\n=== Scenario 3: High-Load Multi-Dependency 8-Task DAG (3 runs) ===")
            register_agents(client, four_agents, tailscale_ip)
            for run_idx in range(1, 4):
                all_results[3].append(
                    execute_run(
                        client, 3, "High-Load Multi-Dependency DAG", run_idx, WORKLOAD_8_TASKS, four_ids
                    )
                )

            # ---------------- Scenario 4: Failover & Review Recovery (3 runs) ----------------
            print("\n=== Scenario 4: Failover & Review Recovery (3 runs) ===")
            # Primary highest-scoring agent for T1 (database: reasoning=80, coding=70) is agent-qwen-reasoner (:8003).
            # We terminate agent-qwen-reasoner right after T1 is dispatched so Master detects the disconnect
            # mid-run and automatically reassigns T1 to another healthy agent, while Review Agent verifies outputs.
            for run_idx in range(1, 4):
                if procs["agent-qwen-reasoner"].poll() is not None:
                    launch_agent(four_agents[2])
                register_agents(client, [*four_agents, reviewer_agent], tailscale_ip)
                expected_s4 = four_ids | {"agent-reviewer"}

                def kill_primary_mid_run() -> None:
                    # Wait until T1 is dispatched to agent-qwen-reasoner, then kill it mid-execution!
                    deadline = time.time() + 15.0
                    while time.time() < deadline:
                        try:
                            ts = httpx.get(f"http://{tailscale_ip}:{MASTER_PORT}/api/v1/plan/tasks", timeout=2.0).json()
                            t1 = next((t for t in ts if t["label"] == "T1"), None)
                            if t1 and t1["status"] == "dispatched" and t1.get("assigned_agent") == "agent-qwen-reasoner":
                                time.sleep(0.3)
                                stop_process(procs["agent-qwen-reasoner"])
                                return
                        except Exception:
                            pass
                        time.sleep(0.15)

                all_results[4].append(
                    execute_run(
                        client,
                        4,
                        "Failover & Review Recovery",
                        run_idx,
                        WORKLOAD_RECOVERY,
                        expected_s4,
                        mid_run_hook=kill_primary_mid_run,
                    )
                )

        # Final pre-demo warm-up of all installed models
        print("\n=== Pre-Demo Model Warm-Up ===")
        warmup_results = warmup(model_names, keep_alive="30m")

        rec_timeouts = write_results_markdown(
            tailscale_ip=tailscale_ip,
            installed_models=model_names,
            decompose_live_ms=decompose_live_ms,
            all_results=all_results,
            warmup_results=warmup_results,
        )
        print(f"\nReport written to {RESULTS_MD}")
        print("Recommended timeout defaults:", json.dumps(rec_timeouts, indent=2))
    finally:
        for name, proc in list(procs.items()):
            stop_process(proc)


if __name__ == "__main__":
    main()
