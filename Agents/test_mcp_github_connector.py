import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

AGENT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(AGENT_DIR))

import mcp_github_connector as connector


def test_search_uses_read_only_github_mcp_issue_tool(monkeypatch):
    monkeypatch.setenv("GITHUB_MCP_TOKEN", "test-token")
    captured = {}

    class FakeHttpClient:
        def __init__(self, *, headers, timeout):
            captured["headers"] = headers
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            del exc_info
            return None

    @asynccontextmanager
    async def fake_streamable_http_client(url, *, http_client):
        captured["url"] = url
        captured["http_client"] = http_client
        read_stream, write_stream = object(), object()
        yield read_stream, write_stream, lambda: None

    class FakeClientSession:
        def __init__(self, read_stream, write_stream):
            captured["session_streams"] = (read_stream, write_stream)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            del exc_info
            return None

        async def initialize(self):
            captured["initialized"] = True

        async def list_tools(self):
            return SimpleNamespace(tools=[
                SimpleNamespace(
                    name="search_issues",
                    inputSchema={
                        "properties": {
                            "query": {"type": "string"},
                            "perPage": {"type": "integer"},
                        }
                    },
                )
            ])

        async def call_tool(self, name, arguments):
            captured["tool_name"] = name
            captured["arguments"] = arguments
            return SimpleNamespace(
                isError=False,
                structuredContent={
                    "issues": [{
                        "title": "Issue title",
                        "bodyText": "Issue description",
                        "repository": {"full_name": "example/project"},
                        "labels": {"nodes": [{"name": "bug"}]},
                        "url": "https://github.com/example/project/issues/1",
                    }]
                },
                content=[],
            )

    monkeypatch.setattr(connector.httpx, "AsyncClient", FakeHttpClient)
    monkeypatch.setattr(connector, "streamable_http_client", fake_streamable_http_client)
    monkeypatch.setattr(connector, "ClientSession", FakeClientSession)

    result = connector.search_github_issues(["calendar", "booking"])

    assert captured["initialized"] is True
    assert captured["url"] == connector.DEFAULT_GITHUB_MCP_URL
    assert captured["headers"]["Authorization"] == "Bearer test-token"
    assert captured["headers"]["X-MCP-Toolsets"] == "issues"
    assert captured["headers"]["X-MCP-Readonly"] == "true"
    assert captured["tool_name"] == "search_issues"
    assert captured["arguments"] == {
        "query": "calendar booking is:issue",
        "perPage": connector.MAX_ISSUES,
    }
    assert result["source"] == "github_mcp"
    assert result["issues"] == [{
        "repo": "example/project",
        "title": "Issue title",
        "body": "Issue description",
        "labels": ["bug"],
        "url": "https://github.com/example/project/issues/1",
    }]


def test_search_requires_dedicated_mcp_token(monkeypatch):
    monkeypatch.delenv("GITHUB_MCP_TOKEN", raising=False)

    with pytest.raises(connector.GitHubMCPError, match="GITHUB_MCP_TOKEN"):
        connector.search_github_issues(["calendar"])


def test_github_mcp_endpoint_is_fixed_to_official_read_only_issues_endpoint():
    assert connector.DEFAULT_GITHUB_MCP_URL == (
        "https://api.githubcopilot.com/mcp/x/issues/readonly"
    )
