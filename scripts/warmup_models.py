"""Pre-demo Ollama model warm-up utility.

Loads every installed Ollama model (or a specified list) into RAM/VRAM with a
configurable `keep_alive` window so live demo runs avoid cold-start stalls.

Usage:
    .venv/bin/python3 scripts/warmup_models.py
    .venv/bin/python3 scripts/warmup_models.py --models qwen3:4b llama3.2:3b --keep-alive 45m
"""

import argparse
import json
import os
import sys
import time

import httpx

OLLAMA_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")


def list_models(client: httpx.Client) -> list[str]:
    resp = client.get("/api/tags", timeout=5.0)
    resp.raise_for_status()
    return [m["name"] for m in resp.json().get("models", []) if m.get("name")]


def warmup(models: list[str] | None = None, keep_alive: str = "30m", ollama_url: str = OLLAMA_URL) -> list[dict]:
    results: list[dict] = []
    with httpx.Client(base_url=ollama_url, timeout=180.0) as client:
        targets = models or list_models(client)
        if not targets:
            print("No Ollama models found to warm up.")
            return results

        for model in targets:
            t0 = time.perf_counter()
            payload: dict = {
                "model": model,
                "prompt": "Reply with OK.",
                "stream": False,
                "keep_alive": keep_alive,
                "options": {"num_predict": 4},
            }
            if model.lower().startswith("qwen3"):
                payload["think"] = False
            try:
                resp = client.post("/api/generate", json=payload)
                resp.raise_for_status()
                elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
                results.append({"model": model, "status": "warm", "warmup_ms": elapsed_ms})
                print(f"  [WARM] {model:<16} ready in {elapsed_ms:>7.1f} ms (keep_alive={keep_alive})")
            except Exception as exc:
                elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
                results.append({"model": model, "status": "error", "error": str(exc), "warmup_ms": elapsed_ms})
                print(f"  [FAIL] {model:<16} error after {elapsed_ms:.1f} ms: {exc}")
    return results


def unload_models(models: list[str], ollama_url: str = OLLAMA_URL) -> None:
    """Unload models from Ollama memory (`keep_alive=0`) to measure a true cold start."""
    with httpx.Client(base_url=ollama_url, timeout=30.0) as client:
        for model in models:
            try:
                client.post("/api/generate", json={"model": model, "prompt": "", "keep_alive": 0, "stream": False})
            except Exception:
                pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Warm up local Ollama models before a demo.")
    parser.add_argument("--models", nargs="*", default=None, help="Specific models to warm up (default: all installed).")
    parser.add_argument("--keep-alive", default="30m", help="Ollama keep_alive duration (default: 30m).")
    parser.add_argument("--ollama-url", default=OLLAMA_URL, help="Ollama server URL.")
    args = parser.parse_args()

    print(f"Warming up Ollama models at {args.ollama_url} (keep_alive={args.keep_alive})...")
    res = warmup(models=args.models, keep_alive=args.keep_alive, ollama_url=args.ollama_url)
    if not res or any(r["status"] != "warm" for r in res):
        sys.exit(1)
    print(f"All {len(res)} model(s) warmed and pinned in memory.")


if __name__ == "__main__":
    main()
