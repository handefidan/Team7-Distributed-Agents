"""Team 7 — Local Live-Ollama Interactive Demo Runner.

Starts Master (:8000) and real local Ollama worker agents (:8001, :8002) using
the models actually installed on this machine (e.g. llama3.2:3b, qwen3:8b).
Falls back to mock mode only if Ollama is unreachable or `--mock` is passed.

Usage:
    .venv/bin/python3 run_local_demo.py          # uses real local Ollama models
    .venv/bin/python3 run_local_demo.py --mock   # offline mock simulation
"""

import json
import os
import subprocess
import sys
import time
import urllib.request

MASTER_PORT = 8000
OLLAMA_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")


def detect_ollama_models() -> list[str]:
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return [m["name"] for m in data.get("models", []) if m.get("name")]
    except Exception:
        return []


def build_workers(installed: list[str], use_mock: bool) -> list[tuple[str, int, str, dict]]:
    if use_mock or not installed:
        return [
            ("coder-agent", 8001, "llama3.2:3b", {"coding": 92, "reasoning": 85, "context": 85}),
            ("reviewer-agent", 8002, "qwen3:8b", {"coding": 85, "reasoning": 92, "context": 90}),
        ]
    # Use up to 2 real installed local models so every task type can be dispatched locally.
    workers: list[tuple[str, int, str, dict]] = []
    for idx, model in enumerate(installed[:2]):
        port = 8001 + idx
        slug = model.split(":")[0].replace(".", "-")
        agent_id = f"local-{slug}-{idx + 1}"
        is_coder = any(k in model.lower() for k in ("qwen", "coder", "code"))
        caps = (
            {"coding": 95, "reasoning": 88, "context": 88}
            if is_coder
            else {"coding": 88, "reasoning": 94, "context": 90}
        )
        workers.append((agent_id, port, model, caps))
    return workers


def wait_for_port(port: int, timeout: float = 15.0) -> bool:
    url = f"http://127.0.0.1:{port}/" if port == MASTER_PORT else f"http://127.0.0.1:{port}/agent/v1/health"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                if resp.status in (200, 404):
                    return True
        except Exception:
            time.sleep(0.3)
    return False


def register_agent(agent_id: str, port: int, model: str, capabilities: dict) -> bool:
    payload = json.dumps({
        "agent_id": agent_id,
        "base_url": f"http://127.0.0.1:{port}",
        "model": model,
        "capabilities": capabilities,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{MASTER_PORT}/api/v1/agents",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status == 201
    except Exception as e:
        print(f"[{agent_id}] Kayıt hatası: {e}")
        return False


def main() -> None:
    use_mock = "--mock" in sys.argv
    installed = [] if use_mock else detect_ollama_models()
    if not installed and not use_mock:
        print("⚠️  Yerel Ollama'ya ulaşılamadı, mock moduna geçiliyor.")
        use_mock = True

    workers = build_workers(installed, use_mock)
    default_master_model = installed[0] if installed else "llama3.2:3b"

    print("=" * 68)
    mode_label = "MOCK SİMÜLASYON" if use_mock else f"🟢 CANLI YEREL OLLAMA ({', '.join(installed[:2])})"
    print(f"⚡ Team 7 — Yerel Etkileşimli Demo | Mod: {mode_label}")
    print("=" * 68)

    base_env = {
        **os.environ,
        "TAILSCALE_IP": "127.0.0.1",
        "AGENT_MOCK": "true" if use_mock else "false",
        "AGENT_MAX_QUEUE": "1",
        "OLLAMA_TIMEOUT_SECONDS": "300",
        "TASK_RESULT_TIMEOUT_SECONDS": "360",
        "MAX_BUSY_WAIT_SECONDS": "600",
        "MASTER_OLLAMA_MODEL": default_master_model,
        # Demo modunda yetenek gereksinimleri 15 puan düşürülür (80->65, 70->55)
        "MAIN_CAPABILITY_THRESHOLD": "65",
        "SECOND_CAPABILITY_THRESHOLD": "55",
    }
    processes: list[subprocess.Popen] = []

    try:
        total = len(workers) + 1
        print(f"[1/{total}] Master Agent başlatılıyor (Port {MASTER_PORT}, Model: {default_master_model})...")
        processes.append(
            subprocess.Popen(
                [sys.executable, "-m", "master.main"],
                env={**base_env, "MASTER_PORT": str(MASTER_PORT)},
            )
        )

        for idx, (agent_id, port, model, _) in enumerate(workers, start=2):
            print(f"[{idx}/{total}] Worker '{agent_id}' başlatılıyor (Port {port}, Model: {model})...")
            worker_env = {**base_env, "AGENT_ID": agent_id, "AGENT_PORT": str(port), "AGENT_MODEL": model}
            processes.append(subprocess.Popen([sys.executable, "-m", "agent.main"], env=worker_env))

        for port in [MASTER_PORT, *(w[1] for w in workers)]:
            if not wait_for_port(port):
                print(f"HATA: Port {port} zamanında yanıt vermedi!")

        if all(register_agent(*w) for w in workers):
            print("✅ Yerel Ollama worker ajanları Master'a bağlandı!")

        print("\n" + "=" * 68)
        print(f"🎉 DEMO HAZIR! Tarayıcıda açın: http://127.0.0.1:{MASTER_PORT}")
        print(" 1. Gereksinim metnini yazın -> '🧩 Görevleri Ayrıştır & DAG Çıkar' butonuna basın.")
        print(" 2. Her görevin üzerindeki '🚀 Dağıt' butonuna tek tek basarak yerel modelinize yaptırın.")
        print(" 3. Görev bitince otomatik ✅ COMPLETED olur -> '📄 Çıktıyı Gör' ile kodu inceleyin.")
        print("Sonlandırmak için Ctrl + C tuşlarına basın...\n")
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nKapatılıyor...")
    finally:
        for p in processes:
            p.terminate()
            p.wait()
        print("Tüm servisler durduruldu.")


if __name__ == "__main__":
    main()
