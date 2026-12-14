"""Tests for the search analytics MCP tool's schema and argument handling."""

import json
from unittest.mock import AsyncMock

import pytest

from src import server


async def test_search_analytics_scope_schema():
    tools = {tool.name: tool for tool in await server.list_tools()}
    properties = tools["gsc_search_analytics"].inputSchema["properties"]

    assert properties["scope"]["enum"] == ["overall", "generativeAi"]
    assert properties["scope"]["default"] == "overall"
    assert "webMultimodal" not in properties["searchType"]["enum"]
    breakdown_properties = tools["gsc_search_appearance_breakdown"].inputSchema["properties"]
    assert "scope" not in breakdown_properties


async def test_search_analytics_dispatch_passes_scope(monkeypatch):
    query = AsyncMock(return_value={"scope": "generativeAi"})
    monkeypatch.setattr(server.search_analytics, "search_analytics", query)
    monkeypatch.setattr(server, "get_exit_ip", AsyncMock(return_value="192.0.2.1"))

    response = await server.call_tool(
        "gsc_search_analytics",
        {
            "siteUrl": "sc-domain:example.com",
            "startDate": "2026-05-18",
            "endDate": "2026-05-18",
            "dimensions": ["date"],
            "scope": "generativeAi",
        },
    )

    query.assert_awaited_once()
    assert query.call_args.kwargs["scope"] == "generativeAi"
    assert json.loads(response[0].text) == {"_exitIp": "192.0.2.1", "scope": "generativeAi"}


async def test_search_analytics_dispatch_validates_before_network(monkeypatch):
    def unexpected_call(*args, **kwargs):
        pytest.fail("Invalid scope combinations must not reach auth or network access")

    monkeypatch.setattr(server, "get_exit_ip", unexpected_call)
    monkeypatch.setattr(server.search_analytics, "load_service_account", unexpected_call)
    monkeypatch.setattr(server.search_analytics, "get_google_access_token", unexpected_call)
    monkeypatch.setattr(server.search_analytics, "get_client", unexpected_call)

    response = await server.call_tool(
        "gsc_search_analytics",
        {
            "siteUrl": "sc-domain:example.com",
            "startDate": "2026-05-18",
            "endDate": "2026-05-18",
            "dimensions": ["query"],
            "scope": "generativeAi",
        },
    )

    error = json.loads(response[0].text)["error"]
    assert "generativeAi" in error
    assert "query" in error
