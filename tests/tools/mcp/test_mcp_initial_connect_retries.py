"""MCP initial-connect retry count: config resolution, per-server override and the park threshold.

The ladder used to be a module constant of 3 retries. A host whose DNS answers late after wake
(interfaces up at 0 s, resolver answering at 67 s in the worst measured park) parked healthy servers
after about 7 s, so the count is now a setting: ``mcp.initial_connect_retries`` in config.yaml, with
an optional per-server ``initial_connect_retries`` override.
"""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

from hermes_cli import config as hermes_config
from tools.mcp import connection as mcp_connection
from tools.mcp import models as mcp_models
from tools.mcp.connection import MCPServerTask, _RetryBudget


def _global_config(monkeypatch, cfg: dict) -> None:
    monkeypatch.setattr(hermes_config, "load_config", lambda *a, **k: cfg)


def test_default_is_the_constant_when_nothing_is_configured(monkeypatch) -> None:
    _global_config(monkeypatch, {})
    assert mcp_models._resolve_initial_connect_retries() == mcp_models._MAX_INITIAL_CONNECT_RETRIES
    assert mcp_models._resolve_initial_connect_retries({"command": "true"}) == 3


def test_global_setting_and_per_server_override(monkeypatch) -> None:
    _global_config(monkeypatch, {"mcp": {"initial_connect_retries": 8}})
    assert mcp_models._resolve_initial_connect_retries({"command": "true"}) == 8
    assert mcp_models._resolve_initial_connect_retries(
        {"command": "true", "initial_connect_retries": 5}
    ) == 5
    assert mcp_models._resolve_initial_connect_retries(
        {"command": "true", "initial_connect_retries": 0}
    ) == 0


@pytest.mark.parametrize("bad", [-1, True, False, "8", 2.5, [], {}])
def test_invalid_per_server_value_falls_back_to_the_global_setting(monkeypatch, caplog, bad) -> None:
    _global_config(monkeypatch, {"mcp": {"initial_connect_retries": 6}})
    with caplog.at_level(logging.WARNING, logger="tools.mcp.client"):
        got = mcp_models._resolve_initial_connect_retries({"initial_connect_retries": bad})
    assert got == 6
    assert "not a non-negative integer" in caplog.text


@pytest.mark.parametrize("bad", [-3, True, "7", 1.5])
def test_invalid_global_value_uses_the_default(monkeypatch, caplog, bad) -> None:
    _global_config(monkeypatch, {"mcp": {"initial_connect_retries": bad}})
    with caplog.at_level(logging.WARNING, logger="tools.mcp.client"):
        got = mcp_models._resolve_initial_connect_retries({"command": "true"})
    assert got == 3
    assert "mcp.initial_connect_retries" in caplog.text


def test_config_load_failure_falls_back_to_the_default(monkeypatch) -> None:
    def boom(*a, **k):
        raise RuntimeError("no config available")

    monkeypatch.setattr(hermes_config, "load_config", boom)
    assert mcp_models._resolve_initial_connect_retries({"command": "true"}) == 3


def _task_with_retries(retries: int) -> MCPServerTask:
    task = MCPServerTask("retry-test")
    task._config = {"command": "true"}
    task._initial_connect_retries = retries
    return task


@pytest.mark.parametrize("retries", [0, 1, 2, 3])
def test_parks_after_the_configured_number_of_retries(monkeypatch, retries) -> None:
    task = _task_with_retries(retries)
    parks: list[str] = []
    backoffs: list[float] = []

    async def fake_park_initial_failure(exc, revival_reason, budget, quiet=False):
        parks.append(revival_reason)
        return False

    async def fake_backoff(budget):
        backoffs.append(budget.backoff)

    monkeypatch.setattr(task, "_park_initial_failure", fake_park_initial_failure)
    monkeypatch.setattr(task, "_backoff_sleep", fake_backoff)
    monkeypatch.setattr(task, "_log_park", lambda *a, **k: None)

    exc = RuntimeError("dns lookup failed")
    budget = _RetryBudget(started=time.monotonic())

    async def run() -> list[bool]:
        return [
            await task._on_initial_connect_error(exc, exc, "transient", budget)
            for _ in range(retries + 1)
        ]

    results = asyncio.run(run())

    assert results[:-1] == [True] * retries
    assert results[-1] is False
    assert budget.initial_retries == retries + 1
    assert len(backoffs) == retries
    assert parks == ["after initial connection failures"]


def test_prepare_run_reads_the_setting(monkeypatch) -> None:
    monkeypatch.setattr(mcp_connection, "_ensure_mcp_sdk", lambda: True)
    _global_config(monkeypatch, {"mcp": {"initial_connect_retries": 4}})

    per_server = MCPServerTask("prep-test")
    assert asyncio.run(per_server._prepare_run({"command": "true", "initial_connect_retries": 7})) is True
    assert per_server._initial_connect_retries == 7

    from_global = MCPServerTask("prep-global")
    assert asyncio.run(from_global._prepare_run({"command": "true"})) is True
    assert from_global._initial_connect_retries == 4
