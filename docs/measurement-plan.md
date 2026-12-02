# Performance & Distributed Execution Measurement Plan

## 1. Objective
Evaluate and compare task execution latency, network round-trip overhead, workload distribution efficiency, and fault-recovery behavior between a single-agent baseline and a 4-agent distributed setup (`qwen3:4b`, `phi4-mini`, `gemma3:4b`, `llama3.2:3b`) running across the Tailnet.

## 2. Target Metrics (`GET /api/v1/plan/tasks` & `GET /api/v1/plan/run`)
For every run, the following metrics will be collected from the Master API:
- **Task Execution Duration (`metrics.execution_ms`):** Elapsed time from initial task dispatch until completion or terminal failure.
- **Dispatch Round-Trip Latency (`metrics.round_trip_ms`):** Network and acknowledgement latency (`POST /agent/v1/tasks`) between the Master and the assigned Worker Agent.
- **Retry & Reassignment Count (`metrics.attempt_count`):** Number of dispatch attempts required per task (including busy/unreachable retries and Review Agent rejections).
- **End-to-End Plan Latency:** Total wall-clock time required to execute the full dependency DAG from start to finish.

## 3. Experimental Scenarios & Repetition Counts

| Scenario | Environment Setup | Workload / Execution Flow | Repetitions |
| :--- | :--- | :--- | :---: |
| **1. Single-Agent Baseline** | 1 worker agent (`qwen3:4b` or `llama3.2:3b`) accepting all task categories | Standard requirement decomposed into 5 subtasks | **3 runs** |
| **2. Distributed Specialized Run** | All 4 agents (`qwen3:4b`, `phi4-mini`, `gemma3:4b`, `llama3.2:3b`) active over Tailscale | Identical 5-subtask requirement from Scenario 1 (measures speedup & capability-based routing) | **5 runs** *(Run 1 treated as cold-start warm-up; average taken over Runs 2–5)* |
| **3. High-Load & Multi-Dependency DAG** | All 4 agents active over Tailscale | Complex requirement with 8–10 subtasks containing parallel branches and sequential `depends_on` chains | **3 runs** |
| **4. Failover & Review Rejection Recovery** | 4 agents active + Review Agent enabled | Simulated worker disconnect mid-run or Review Agent rejection (`REJECTED`) to measure reassignment latency | **3 runs** |

## 4. Execution Protocol
1. Reset the Master state before every individual run via `POST /api/v1/plan/reset`.
2. Verify all target agents are online and `idle` via `GET /api/v1/agents/health`.
3. Decompose and execute the scenario workload via `POST /api/v1/requirements/decompose_and_map` followed by `POST /api/v1/plan/run?wait=true`.
4. Export and archive the full JSON response from `GET /api/v1/plan/tasks` along with the `RunReport` summary for each repetition.
