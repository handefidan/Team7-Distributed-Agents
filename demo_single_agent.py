"""Team 7 — Single-Agent Local Demo (Code-Only -> ZIP / GitHub).

Reads GitHub credentials from `github_config.json` (`github_token` and
`github_owner`), starts ONE Master (:8000) and ONE local Ollama worker agent
(:8001) on this PC so you can easily inspect the exact generated code output,
download it as a ZIP, or publish it to your dedicated GitHub account.

Usage:
    .venv/bin/python3 demo_single_agent.py
    .venv/bin/python3 demo_single_agent.py --model qwen3:8b
    .venv/bin/python3 demo_single_agent.py --auto "Build a simple Flask calculator API with unit tests"
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
import zipfile

from master.exporter import format_folder_tree, load_github_config

MASTER_PORT = 8000
AGENT_PORT = 8001
AGENT_ID = "local-single-coder"
OLLAMA_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
CONFIG_FILE = Path(__file__).resolve().parent / "github_config.json"


def detect_ollama_model(preferred: str | None = None) -> str:
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=3) as resp:
            models = [m["name"] for m in json.loads(resp.read().decode("utf-8")).get("models", []) if m.get("name")]
    except Exception as exc:
        print(f"❌ Yerel Ollama'ya ({OLLAMA_URL}) bağlanılamadı: {exc}")
        print("   Lütfen önce `ollama serve` çalıştırın.")
        sys.exit(1)

    if not models:
        print("❌ Ollama'da kurulu model yok (`ollama pull llama3.2:3b`).")
        sys.exit(1)

    if preferred and preferred in models:
        return preferred
    for candidate in ("llama3.2:3b", "qwen3:8b", "qwen3:4b", "llama3.2"):
        if candidate in models:
            return candidate
    return models[0]


def wait_for_url(url: str, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                if resp.status in (200, 404):
                    return True
        except Exception:
            time.sleep(0.3)
    return False


def post_json(url: str, payload: dict, timeout: float = 180.0) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_json(url: str, timeout: float = 30.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_auto_check(requirement: str, has_github: bool) -> None:
    base = f"http://127.0.0.1:{MASTER_PORT}"
    print(f"\n📝 [1/3] Gereksinim ayrıştırılıyor (decompose): {requirement}")
    tasks = post_json(f"{base}/api/v1/requirements/decompose_and_map", {"requirement_text": requirement})
    print(f"   → {len(tasks)} alt görev oluştu: {', '.join(t['label'] for t in tasks)}")

    print("🤖 [2/3] Tek yerel ajan tüm görevlerin kodunu yazıyor (plan/run)...")
    report = post_json(f"{base}/api/v1/plan/run?wait=true", {}, timeout=600.0)
    print(f"   → Tamamlanan: {report.get('completed')} | Hatalı: {report.get('failed')}")

    print("\n📂 [3/3] Düzenli Klasör Yapısı (Kategorilere Göre):")
    exported = get_json(f"{base}/api/v1/plan/export/files")
    file_map = {f["path"]: f["content"] for f in exported.get("files", [])}
    print(format_folder_tree(file_map, exported.get("project_slug", "generated-project")))

    # Save ZIP locally & verify folder structure inside ZIP
    zip_path = Path(__file__).resolve().parent / "demo_output.zip"
    with urllib.request.urlopen(f"{base}/api/v1/plan/export/zip", timeout=30) as resp:
        zip_path.write_bytes(resp.read())
    with zipfile.ZipFile(zip_path, "r") as zf:
        entries = sorted(zf.namelist())
    print(f"\n📦 ZIP kaydedildi ({len(entries)} dosya): {zip_path}")
    for entry in entries:
        print(f"   • {entry}")

    if has_github:
        print("🐙 github_config.json dolu → Özel GitHub hesabına gönderiliyor...")
        pub = post_json(f"{base}/api/v1/plan/export/github", {}, timeout=120.0)
        print(f"✅ GitHub Repo: {pub['repo_url']} ({pub['file_count']} dosya yüklendi)")
    else:
        print("ℹ️  github_config.json boş olduğu için GitHub push atlandı (doldurup tekrar deneyebilirsiniz).")


def main() -> None:
    parser = argparse.ArgumentParser(description="Single-agent local code-only demo (ZIP + GitHub).")
    parser.add_argument("--model", default=None, help="Local Ollama model name (default: auto).")
    parser.add_argument(
        "--auto",
        default=None,
        help="Optional: automatically decompose, run with the single agent, print files, save ZIP, and push to GitHub.",
    )
    args = parser.parse_args()

    model = detect_ollama_model(args.model)
    gh = load_github_config(CONFIG_FILE)
    has_gh = bool(gh["github_token"])

    print("=" * 68)
    print("⚡ Team 7 — Tek Ajanlı Yerel Kod Üretim & GitHub/ZIP Demosu")
    print("=" * 68)
    print(f"🤖 Yerel Model     : {model} (tek ajan: {AGENT_ID})")
    print(f"📄 Config Dosyası  : {CONFIG_FILE}")
    print(
        f"🐙 GitHub Durumu   : {'🟢 Hazır (owner: ' + (gh['github_owner'] or 'otomatik') + ')' if has_gh else '⚪ Boş (sadece ZIP / arayüzden token girilebilir)'}"
    )

    env = {
        **os.environ,
        "TAILSCALE_IP": "127.0.0.1",
        "AGENT_MOCK": "false",
        "AGENT_MAX_QUEUE": "1",
        "OLLAMA_TIMEOUT_SECONDS": "300",
        "TASK_RESULT_TIMEOUT_SECONDS": "360",
        "MAX_BUSY_WAIT_SECONDS": "600",
        "MASTER_OLLAMA_MODEL": model,
        "MASTER_AGENTS_FILE": "__no_default_agents__",  # Start clean with ONLY our single local agent
        "MAIN_CAPABILITY_THRESHOLD": "55",
        "SECOND_CAPABILITY_THRESHOLD": "45",
        "GITHUB_CONFIG_FILE": str(CONFIG_FILE),
    }

    procs: list[subprocess.Popen] = []
    try:
        print(f"\n[1/2] Master başlatılıyor (http://127.0.0.1:{MASTER_PORT})...")
        procs.append(
            subprocess.Popen([sys.executable, "-m", "master.main"], env={**env, "MASTER_PORT": str(MASTER_PORT)})
        )
        print(f"[2/2] Tek Worker Ajan başlatılıyor (http://127.0.0.1:{AGENT_PORT}, model={model})...")
        procs.append(
            subprocess.Popen(
                [sys.executable, "-m", "agent.main"],
                env={**env, "AGENT_ID": AGENT_ID, "AGENT_PORT": str(AGENT_PORT), "AGENT_MODEL": model},
            )
        )

        if not wait_for_url(f"http://127.0.0.1:{MASTER_PORT}/") or not wait_for_url(
            f"http://127.0.0.1:{AGENT_PORT}/agent/v1/health"
        ):
            print("❌ Servisler zamanında ayağa kalkmadı!")
            sys.exit(1)

        post_json(
            f"http://127.0.0.1:{MASTER_PORT}/api/v1/agents",
            {
                "agent_id": AGENT_ID,
                "base_url": f"http://127.0.0.1:{AGENT_PORT}",
                "model": model,
                "capabilities": {"coding": 95, "reasoning": 95, "context": 95},
            },
        )
        print(f"✅ '{AGENT_ID}' ({model}) tek ajan olarak Master'a bağlandı!")

        if args.auto:
            run_auto_check(args.auto, has_gh)
            return

        print("\n" + "=" * 68)
        print(f"🎉 TEK AJANLI DEMO HAZIR → Tarayıcıda aç: http://127.0.0.1:{MASTER_PORT}")
        print(" 1. Konuyu yaz -> '🧩 Görevleri Ayrıştır & DAG Çıkar'")
        print(" 2. '🚀 Tüm Planı Çalıştır' veya tek tek '🚀 Dağıt' ile tek ajana kodu yazdır.")
        print(" 3. '📂 Kod Dosyaları' ile temiz çıktıyı kontrol et, '📦 ZIP İndir' veya '🐙 GitHub'a Gönder'e bas!")
        print("Durdurmak için Ctrl + C...\n")
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nKapatılıyor...")
    finally:
        for p in procs:
            p.terminate()
            p.wait()
        print("Servisler durduruldu.")


if __name__ == "__main__":
    main()
