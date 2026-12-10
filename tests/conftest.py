"""Keeps every test away from a real Ollama server (known issue KI-01).

Many tests create the master or an agent without passing a fake Ollama. When Ollama
was running on the developer's machine, those tests reached the real model, got a
different plan (e.g. 6 tasks labelled LT001…) and failed, and the suite took minutes.

Here the default Ollama connection of `master.main.create_app` and `agent.main.create_app`
behaves as if Ollama were not running (connection refused), which is exactly what CI
sees. Tests that pass their own `ollama_transport` are not affected. This file runs
before the test modules are imported, so their `from ... import create_app` picks up
the wrapped function.
"""

import functools

import httpx

import agent.main
import master.main


def _ollama_not_running(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("Ollama is not reachable in tests", request=request)


def _without_real_ollama(create_app):
    @functools.wraps(create_app)
    def wrapper(*args, ollama_transport=None, **kwargs):
        if ollama_transport is None:
            ollama_transport = httpx.MockTransport(_ollama_not_running)
        return create_app(*args, ollama_transport=ollama_transport, **kwargs)

    return wrapper


master.main.create_app = _without_real_ollama(master.main.create_app)
agent.main.create_app = _without_real_ollama(agent.main.create_app)
