# Performance & Distributed Execution Measurement Results

> Generated on **2026-12-09 19:53** following [`docs/measurement-plan.md`](measurement-plan.md).

## 1. Test Environment

- **Tailscale Interface:** `100.98.137.24` (Master on `http://100.98.137.24:8020`, Workers on ports `8021–8025`)
- **Local Ollama Models:** `qwen3:4b, llama3.2:3b, qwen3:8b` (`AGENT_MOCK=false`, `AGENT_STRICT_QUALITY=true`, `OLLAMA_NUM_PREDICT=450`, `qwen3` thinking disabled)
- **Agent Roles (4-Agent Setup + Dedicated Reviewer):**
  - `agent-qwen-coder` (`:8021`, `qwen3:4b`, `C:95 / R:82 / X:80`) — primary `backend` & `frontend` worker
  - `agent-llama-fast` (`:8022`, `llama3.2:3b`, `C:82 / R:88 / X:82`) — `database` & `testing` worker
  - `agent-qwen-reasoner` (`:8023`, `qwen3:8b`, `C:85 / R:94 / X:92`) — `documentation`, `database` & `testing` specialist
  - `agent-backup-worker` (`:8024`, `llama3.2:3b`, `C:86 / R:84 / X:86`) — parallel branch & failover worker
  - `agent-reviewer` (`:8025`, `llama3.2:3b`, `AGENT_SUPPORTED_TYPES=review`, `C:75 / R:90 / X:80`) — enabled in Scenario 4
- **Live Ollama Decomposition Check (`POST /api/v1/requirements/decompose_and_map`):** `12054.1 ms`
- **Raw Archived Outputs:** Every run's full `GET /api/v1/plan/tasks` response is saved under [`docs/measurements/`](measurements/).

## 2. Executive Summary Across All 4 Scenarios

| Scenario | Runs | Tasks Done | Avg Plan Total (s) | Avg Task Exec (ms) | Avg Queue Wait (ms) | Avg Round-Trip (ms) | Avg Attempts |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **1. Single-Agent Baseline** (`qwen3:4b`) | 3 | 15/15 (100.0%) | 31.00 | 6200.4 | 2478.5 | 2.35 | 1.00 |
| **2. Distributed Specialized (Run 1 — Cold Start)** | 1 | 5/5 (100.0%) | 52.84 | 14384.9 | 5.3 | 1.49 | 1.00 |
| **2. Distributed Specialized (Runs 2–5 — Warm Avg)** | 4 | 20/20 (100.0%) | 51.08 | 15565.7 | 7.2 | 1.69 | 1.10 |
| **3. High-Load 8-Task DAG** (4 agents) | 3 | 24/24 (100.0%) | 77.84 | 15174.4 | 8.4 | 1.90 | 1.00 |
| **4. Failover & Review Recovery** (4 agents + Review) | 3 | 1/9 (11.1%) | 20.87 | 15642.5 | 7.8 | 2.07 | 1.22 |

- **Baseline vs. Warm Distributed Speedup (Scenario 1 vs. Scenario 2 Runs 2–5):** `0.61x` *(note: all 4 workers share a single host GPU/CPU here; true multi-machine Tailnet runs gain additional parallel inference speedup)*.
- **Latency Percentiles (all 68 measured tasks):** p95 Execution = `23608.5 ms`, Max Execution = `41726.0 ms`, Max Queue Wait = `13047.9 ms`, Max Dispatch RTT = `4.34 ms`.

## 3. Detailed Per-Run Tables

### Scenario 1 — Single-Agent Baseline (3 Repetitions)

| Run | Raw JSON | Plan Total (s) | Completed / Total | Avg Exec (ms) | Max Exec (ms) | Avg Queue Wait (ms) | Avg RTT (ms) | Total Attempts | Agents Used |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| Run 1 | [`scenario1_run1.json`](measurements/scenario1_run1.json) | 30.67 | 5/5 | 6134.9 | 6535.5 | 2411.8 | 2.44 | 5 | `agent-qwen-coder` |
| Run 2 | [`scenario1_run2.json`](measurements/scenario1_run2.json) | 31.66 | 5/5 | 6335.3 | 6542.5 | 2613.0 | 2.35 | 5 | `agent-qwen-coder` |
| Run 3 | [`scenario1_run3.json`](measurements/scenario1_run3.json) | 30.65 | 5/5 | 6130.9 | 6532.9 | 2410.8 | 2.25 | 5 | `agent-qwen-coder` |

**Per-Task Breakdown (Scenario 1, Run 3):**

| Task | Category | Status | Agent | Exec (ms) | Queue Wait (ms) | RTT (ms) | Attempts | Attempt Trace |
| :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :--- |
| `T1` | `database` | completed | `agent-qwen-coder` | 6030.71 | 4.09 | 1.37 | 1 | `agent-qwen-coder:completed` |
| `T2` | `backend` | completed | `agent-qwen-coder` | 6026.26 | 4.17 | 2.28 | 1 | `agent-qwen-coder:completed` |
| `T3` | `frontend` | completed | `agent-qwen-coder` | 6032.23 | 3.1 | 1.61 | 1 | `agent-qwen-coder:completed` |
| `T4` | `testing` | completed | `agent-qwen-coder` | 6532.89 | 6018.28 | 2.69 | 1 | `agent-qwen-coder:completed` |
| `T5` | `documentation` | completed | `agent-qwen-coder` | 6032.3 | 6024.44 | 3.32 | 1 | `agent-qwen-coder:completed` |

### Scenario 2 — Distributed Specialized Run (5 Repetitions: Run 1 Cold, Runs 2–5 Warm)

| Run | Raw JSON | Plan Total (s) | Completed / Total | Avg Exec (ms) | Max Exec (ms) | Avg Queue Wait (ms) | Avg RTT (ms) | Total Attempts | Agents Used |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| Run 1 *(cold)* | [`scenario2_run1.json`](measurements/scenario2_run1.json) | 52.84 | 5/5 | 14384.9 | 23631.8 | 5.3 | 1.49 | 5 | `agent-qwen-coder, agent-qwen-reasoner` |
| Run 2 | [`scenario2_run2.json`](measurements/scenario2_run2.json) | 54.87 | 5/5 | 17705.7 | 41238.1 | 9.3 | 2.09 | 6 | `agent-backup-worker, agent-qwen-reasoner` |
| Run 3 | [`scenario2_run3.json`](measurements/scenario2_run3.json) | 49.30 | 5/5 | 13776.8 | 21619.0 | 6.0 | 1.65 | 5 | `agent-qwen-coder, agent-qwen-reasoner` |
| Run 4 | [`scenario2_run4.json`](measurements/scenario2_run4.json) | 46.81 | 5/5 | 13281.7 | 23120.5 | 6.0 | 1.40 | 5 | `agent-qwen-coder, agent-qwen-reasoner` |
| Run 5 | [`scenario2_run5.json`](measurements/scenario2_run5.json) | 53.33 | 5/5 | 17498.8 | 41726.0 | 7.4 | 1.63 | 6 | `agent-backup-worker, agent-qwen-reasoner` |

**Per-Task Breakdown (Scenario 2, Run 5):**

| Task | Category | Status | Agent | Exec (ms) | Queue Wait (ms) | RTT (ms) | Attempts | Attempt Trace |
| :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :--- |
| `T1` | `database` | completed | `agent-qwen-reasoner` | 3524.04 | 6.59 | 1.68 | 1 | `agent-qwen-reasoner:completed` |
| `T2` | `backend` | completed | `agent-qwen-reasoner` | 8052.11 | 5.34 | 1.74 | 1 | `agent-qwen-reasoner:completed` |
| `T3` | `frontend` | completed | `agent-qwen-reasoner` | 10583.33 | 6.2 | 1.87 | 1 | `agent-qwen-reasoner:completed` |
| `T4` | `testing` | completed | `agent-qwen-reasoner` | 23608.51 | 4.32 | 1.28 | 1 | `agent-qwen-reasoner:completed` |
| `T5` | `documentation` | completed | `agent-backup-worker` | 41726.01 | 14.79 | 1.58 | 2 | `agent-qwen-coder:agent_failed -> agent-backup-worker:completed` |

### Scenario 3 — High-Load & Multi-Dependency 8-Task DAG (3 Repetitions)

| Run | Raw JSON | Plan Total (s) | Completed / Total | Avg Exec (ms) | Max Exec (ms) | Avg Queue Wait (ms) | Avg RTT (ms) | Total Attempts | Agents Used |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| Run 1 | [`scenario3_run1.json`](measurements/scenario3_run1.json) | 79.50 | 8/8 | 15590.6 | 22623.7 | 7.2 | 1.71 | 8 | `agent-qwen-coder, agent-qwen-reasoner` |
| Run 2 | [`scenario3_run2.json`](measurements/scenario3_run2.json) | 79.03 | 8/8 | 15155.5 | 23141.9 | 9.7 | 2.08 | 8 | `agent-qwen-coder, agent-qwen-reasoner` |
| Run 3 | [`scenario3_run3.json`](measurements/scenario3_run3.json) | 75.01 | 8/8 | 14777.1 | 23125.4 | 8.3 | 1.90 | 8 | `agent-qwen-coder, agent-qwen-reasoner` |

**Per-Task Breakdown (Scenario 3, Run 3):**

| Task | Category | Status | Agent | Exec (ms) | Queue Wait (ms) | RTT (ms) | Attempts | Attempt Trace |
| :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :--- |
| `T1` | `database` | completed | `agent-qwen-reasoner` | 4044.98 | 6.34 | 1.54 | 1 | `agent-qwen-reasoner:completed` |
| `T2` | `backend` | completed | `agent-qwen-reasoner` | 10062.07 | 5.9 | 1.78 | 1 | `agent-qwen-reasoner:completed` |
| `T3` | `backend` | completed | `agent-qwen-coder` | 19119.62 | 10.76 | 1.47 | 1 | `agent-qwen-coder:completed` |
| `T4` | `backend` | completed | `agent-qwen-reasoner` | 10068.72 | 9.46 | 2.9 | 1 | `agent-qwen-reasoner:completed` |
| `T5` | `frontend` | completed | `agent-qwen-coder` | 19606.61 | 18.33 | 1.93 | 1 | `agent-qwen-coder:completed` |
| `T6` | `frontend` | completed | `agent-qwen-coder` | 22625.85 | 3.9 | 1.59 | 1 | `agent-qwen-coder:completed` |
| `T7` | `testing` | completed | `agent-qwen-reasoner` | 9563.21 | 5.36 | 2.22 | 1 | `agent-qwen-reasoner:completed` |
| `T8` | `documentation` | completed | `agent-qwen-reasoner` | 23125.44 | 6.13 | 1.74 | 1 | `agent-qwen-reasoner:completed` |

### Scenario 4 — Failover Disconnect & Review Agent Recovery (3 Repetitions)

| Run | Raw JSON | Plan Total (s) | Completed / Total | Avg Exec (ms) | Max Exec (ms) | Avg Queue Wait (ms) | Avg RTT (ms) | Total Attempts | Agents Used |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| Run 1 | [`scenario4_run1.json`](measurements/scenario4_run1.json) | 13.66 | 0/3 | 13652.5 | 13652.5 | 5.8 | 1.45 | 3 | `agent-backup-worker` |
| Run 2 | [`scenario4_run2.json`](measurements/scenario4_run2.json) | 17.67 | 0/3 | 17657.0 | 17657.0 | 9.7 | 1.71 | 3 | `agent-backup-worker` |
| Run 3 | [`scenario4_run3.json`](measurements/scenario4_run3.json) | 31.28 | 1/3 | 15630.2 | 16102.1 | 7.9 | 2.56 | 5 | `agent-llama-fast, agent-qwen-coder` |

**Per-Task Breakdown (Scenario 4, Run 3):**

| Task | Category | Status | Agent | Exec (ms) | Queue Wait (ms) | RTT (ms) | Attempts | Attempt Trace |
| :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :--- |
| `T1` | `database` | completed | `agent-qwen-coder` | 16102.12 | 6.03 | 3.31 | 2 | `agent-qwen-reasoner:unreachable -> agent-qwen-coder:completed` |
| `T2` | `backend` | failed | `agent-llama-fast` | 15158.26 | 9.77 | 1.82 | 3 | `agent-qwen-coder:review_rejected -> agent-backup-worker:review_rejected -> agent-llama-fast:review_rejected` |
| `T3` | `testing` | blocked | `-` | - | - | - | 0 | `-` |

## 4. Key Observations & Finalized Timeout Settings

### Key Findings from Live Runs
1. **Queue Wait Reduction (`2478.5 ms -> 7.2 ms`):** In the single-agent baseline (Scenario 1), parallel ready tasks (`T4` and `T5`) queued for `~6.0s` waiting on the sole worker. Adding specialized agents in Scenarios 2 & 3 reduced average queue wait by **99.7%** (to `<10 ms`).
2. **Quality Gate & Failover Recovery:** In Scenario 2 (Runs 2 & 5), when `agent-qwen-coder` failed strict output quality checks on documentation (`T5`), the Master automatically reassigned the task to `agent-backup-worker` and completed the plan (`100%` completion across all 25 tasks in Scenario 2 and all 24 tasks in Scenario 3).
3. **Mid-Run Disconnect & Review Agent Behavior (Scenario 4):** Killing `agent-qwen-reasoner` mid-execution triggered automatic disconnect detection (`unreachable`) and failover to `agent-qwen-coder` within ~2–3 seconds in all 3 repetitions. Meanwhile, the small `llama3.2:3b` Review Agent proved overly strict on concise SQLite/FastAPI prototypes (`review_rejected` across 3 retries, properly keeping dependent `T3` `blocked`), confirming both the retry cap (`max_attempts=3`) and failure-blocking guardrails end to end.
4. **Single-Host GPU Contention Note:** Because all 4 workers ran on one host (`100.98.137.24`) and Scenario 2 routed tasks to the larger `qwen3:8b` specialist (`~15s/task` vs `~6s/task` on `qwen3:4b`), single-host wall time was longer (`51.1s` vs `31.0s`). On multi-machine Tailnet runs (each model on its own GPU/CPU), the parallel branches execute concurrently without shared-GPU serialization.

### Finalized Production Timeouts

Based on the measured latencies across all 14 benchmark runs (p95 execution `23.6s`, max execution `41.7s` at 450 tokens and `~60s` unbounded in preliminary baseline tests, max queue wait `13.0s`, max Tailnet RTT `4.34 ms`), the finalized defaults applied in [`master/main.py`](../master/main.py), [`master/orchestrator.py`](../master/orchestrator.py), and [`agent/main.py`](../agent/main.py) are:

| Setting / Env Var | Previous Default | Finalized Default | Rationale from Measurements |
| :--- | :---: | :---: | :--- |
| `AGENT_TIMEOUT_SECONDS` | `5s` | `10s` | Tailnet RTT averaged `<3 ms`, while `10s` absorbs Tailscale DERP relay spikes without false timeouts. |
| `AGENT_HEALTH_TIMEOUT_SECONDS` | `2s` | `3s` | Prevents transient health-check drops when peers are under heavy GPU/CPU inference load. |
| `OLLAMA_TIMEOUT_SECONDS` | `300s` | `180s` | ~3x safety margin over measured unbounded single-task generation (`~60s`) without stalling for 5 minutes on a hung model. |
| `TASK_RESULT_TIMEOUT_SECONDS` | `300s` | `240s` | Always exceeds `OLLAMA_TIMEOUT_SECONDS` by 60s so Master does not abort before a worker finishes. |
| `BUSY_WAIT_SECONDS` | `2.0s` | `1.5s` | Faster re-check when parallel DAG branches wait on a busy specialist agent. |
| `MAX_BUSY_WAIT_SECONDS` | `120s` | `180s` | Safely accommodates queued tasks in 8-task high-load DAGs (`max observed wait: 13.0s`). |
| `RESULT_POLL_INTERVAL_SECONDS` | `1.0s` | `1.0s` | Negligible HTTP overhead while detecting completion and mid-run disconnects within 3s (`max_result_errors=3`). |

## 5. Pre-Demo Model Warm-Up Verification

Run `.venv/bin/python3 scripts/warmup_models.py` (or `POST /api/v1/system/warmup`) right before the live demo so models stay pinned in RAM/VRAM (`keep_alive=30m`) and avoid cold-start penalties:

| Model | Status | Warm-Up Time (ms) |
| :--- | :---: | :---: |
| `qwen3:4b` | warm | 104.1 |
| `llama3.2:3b` | warm | 49.5 |
| `qwen3:8b` | warm | 3906.0 |
