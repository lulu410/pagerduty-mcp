"""Exercise the tools through the real MCP layer (in-process client)."""

import os

import httpx
import pytest
from mcp import Client

from pagerduty_mcp import server
from pagerduty_mcp.client import PagerDutyClient

from .conftest import service


@pytest.fixture
async def pd(sleeper):
    """Inject a test PagerDuty client. (The MCP Client itself is opened inside each
    test: anyio task groups can't span pytest-asyncio fixture setup/teardown.)"""
    c = PagerDutyClient("test-token", sleep=sleeper)
    server.set_client(c)
    yield c
    server.set_client(None)
    await c.aclose()


async def test_tools_are_listed_read_only_with_documented_args(pd):
    async with Client(server.mcp) as mcp_client:
        listed = {t.name: t for t in (await mcp_client.list_tools()).tools}
        assert {"get_oncall_for_service", "list_open_incidents", "get_incident_context", "list_services"} <= set(listed)
        for t in listed.values():
            assert t.annotations.read_only_hint is True
        props = listed["list_open_incidents"].input_schema["properties"]
        assert set(props["urgency"]["anyOf"][0]["enum"]) == {"high", "low"}
        assert "description" in props["service"]


async def test_tool_success_returns_structured_content(pd, api):
    async with Client(server.mcp) as mcp_client:
        api.get("/services").mock(return_value=httpx.Response(200, json={"services": [service()], "more": False}))
        result = await mcp_client.call_tool("list_services", {})
        assert not result.is_error
        assert result.structured_content["services"][0]["name"] == "Payments"


async def test_input_error_becomes_tool_error_for_the_model(pd, api):
    async with Client(server.mcp) as mcp_client:
        api.get("/services").mock(return_value=httpx.Response(200, json={"services": [], "more": False}))
        result = await mcp_client.call_tool("get_oncall_for_service", {"service": "ghost"})
        assert result.is_error
        assert "list_services" in result.content[0].text


async def test_rate_limit_error_is_marked_retryable(pd, api):
    async with Client(server.mcp) as mcp_client:
        api.get("/incidents").mock(return_value=httpx.Response(429, headers={"retry-after": "120"}, json={}))
        result = await mcp_client.call_tool("list_open_incidents", {})
        assert result.is_error
        assert "[retryable]" in result.content[0].text


async def test_invalid_args_rejected_by_schema(pd):
    async with Client(server.mcp) as mcp_client:
        result = await mcp_client.call_tool("list_open_incidents", {"urgency": "medium"})
        assert result.is_error


async def test_missing_token_is_reported_not_crashed(monkeypatch):
    server.set_client(None)
    monkeypatch.delenv("PAGERDUTY_API_TOKEN", raising=False)
    async with Client(server.mcp) as c:
        result = await c.call_tool("list_services", {})
    assert result.is_error
    assert "PAGERDUTY_API_TOKEN" in result.content[0].text


@pytest.mark.skipif(not os.environ.get("PD_LIVE"), reason="set PD_LIVE=1 and PAGERDUTY_API_TOKEN to hit the real API")
async def test_live_smoke():
    server.set_client(None)
    async with Client(server.mcp) as c:
        oc = await c.call_tool("get_oncall_for_service", {"service": "Widget Pro Beta"})
        inc = await c.call_tool("list_open_incidents", {})
    server.set_client(None)
    assert not oc.is_error and oc.structured_content["on_call"]
    assert not inc.is_error
