"""Shared test fixtures for the mcp package's test suite."""

from __future__ import annotations

import functools
import importlib
from pathlib import Path

import pytest
from hailhq.mcp import tools
from hailhq.mcp.discovery_auth import _reset_anon_init_rate_state_for_tests
from hailhq.mcp.output_schemas import OUTPUT_SCHEMAS
from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
from mcp.types import Tool

_VALIDATORS = {name: Draft202012Validator(s) for name, s in OUTPUT_SCHEMAS.items()}
# Tools that returned a success result (no ``error`` text) during this run.
_CHECKED_SUCCESSES: set[str] = set()
_deselected = False


def _assert_result_matches(name: str, result: object) -> None:
    validator = _VALIDATORS.get(name)
    if validator is None or not isinstance(result, dict):
        return
    error = best_match(validator.iter_errors(result))
    assert error is None, (
        f"{name} result does not match its output schema: "
        f"{error.json_path}: {error.message}"
    )
    if not isinstance(result.get("error"), str):
        _CHECKED_SUCCESSES.add(name)


def pytest_deselected(items) -> None:
    global _deselected
    _deselected = True


def pytest_sessionfinish(session, exitstatus) -> None:
    """After a full passing run, every tool has had a success result checked.

    A new tool needs a test that gets a success result from it; the cases in
    ``test_tool_results.py`` are one way.
    """
    every_file = {p.name for p in Path(__file__).parent.glob("test_*.py")}
    ran = {Path(str(item.path)).name for item in session.items}
    if exitstatus != 0 or _deselected or ran != every_file:
        return
    missing = sorted(set(OUTPUT_SCHEMAS) - _CHECKED_SUCCESSES)
    if missing:
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        reporter.write_line(
            f"No test checked a success result of these tools: {missing}", red=True
        )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def _checked(name: str, fn):
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        result = await fn(*args, **kwargs)
        _assert_result_matches(name, result)
        return result

    return wrapper


@pytest.fixture(autouse=True)
def _results_match_output_schemas(monkeypatch):
    """Every tool result a test gets must match the output schema MCP
    clients check it against.

    Covers both ways tests reach a tool: the tool functions in
    ``hailhq.mcp.tools`` (the registered tools call them by name) and
    ``call_tool`` on the server, which also covers tools that call the
    client directly. The tests' API responses go through the same
    HailClient models the live server uses.
    """
    for name in OUTPUT_SCHEMAS:
        fn = getattr(tools, name, None)
        if fn is not None:
            monkeypatch.setattr(tools, name, _checked(name, fn))
    call_tool = tools.TaggedMCPServer.call_tool

    async def checked_call_tool(self, name, arguments, context=None):
        result = await call_tool(self, name, arguments, context)
        _assert_result_matches(name, getattr(result, "structured_content", None))
        return result

    monkeypatch.setattr(tools.TaggedMCPServer, "call_tool", checked_call_tool)


@pytest.fixture(autouse=True)
def _reset_discovery_auth_rate_state():
    """DiscoveryAuthMiddleware's anonymous-initialize rate cap is a
    module-level, process-wide counter keyed by remote IP. httpx's
    ASGITransport defaults every test to the same synthetic client address
    (127.0.0.1:123 — see httpx.ASGITransport.__init__), so without this
    reset, one test's initialize calls would count against every other
    test's budget and could spuriously trip the cap. Resets before AND
    after each test so ordering never matters.
    """
    _reset_anon_init_rate_state_for_tests()
    yield
    _reset_anon_init_rate_state_for_tests()


@pytest.fixture()
async def tools_by_name(monkeypatch) -> dict[str, Tool]:
    """Every tool the static-key server lists, by name."""
    monkeypatch.setattr("hailhq.core.config.settings.hail_auth_url", "")
    monkeypatch.setattr("hailhq.core.config.settings.hail_api_key", "hl_live_test")
    import hailhq.mcp.server as srv

    srv = importlib.reload(srv)
    return {t.name: t for t in await srv.mcp_app.list_tools()}
