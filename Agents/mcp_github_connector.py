"""Read-only GitHub issue search through the hosted GitHub MCP server."""

import asyncio
import json
import os
from typing import Any
from urllib.parse import urlparse

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError


DEFAULT_GITHUB_MCP_URL = "https://api.githubcopilot.com/mcp/x/issues/readonly"
MAX_ISSUES = 3


class GitHubMCPError(RuntimeError):
    """Raised when the GitHub MCP server cannot provide issue search results."""


def _issue_list(payload: Any) -> list[dict[str, Any]] | None:
    if isinstance(payload, list):
        if all(isinstance(item, dict) for item in payload):
            return payload
        return None
    if not isinstance(payload, dict):
        return None

    for key in ("issues", "items", "results", "nodes"):
        candidate = payload.get(key)
        if isinstance(candidate, list) and all(isinstance(item, dict) for item in candidate):
            return candidate

    for value in payload.values():
        nested = _issue_list(value)
        if nested is not None:
            return nested
    return None


def _normalize_issues(payload: Any) -> list[dict[str, Any]]:
    items = _issue_list(payload)
    if items is None:
        raise GitHubMCPError("GitHub MCP returned issue data in an unsupported format.")

    normalized = []
    for item in items[:MAX_ISSUES]:
        repository = item.get("repository")
        if isinstance(repository, dict):
            repo = repository.get("full_name") or repository.get("name", "")
        else:
            repo = item.get("repo") or ""

        repository_url = item.get("repository_url", "")
        if not repo and repository_url:
            parsed = urlparse(str(repository_url))
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) >= 2:
                repo = "/".join(parts[-2:])

        labels = item.get("labels", [])
        if isinstance(labels, dict):
            labels = labels.get("nodes", [])
        if isinstance(labels, list):
            labels = [
                label.get("name", "") if isinstance(label, dict) else str(label)
                for label in labels
            ]
        else:
            labels = []

        normalized.append({
            "repo": str(repo or "GitHub"),
            "title": str(item.get("title") or ""),
            "body": str(item.get("body") or item.get("bodyText") or "")[:500],
            "labels": [label for label in labels if label][:5],
            "url": str(item.get("html_url") or item.get("url") or ""),
        })
    return normalized


def _search_arguments(tool_schema: dict[str, Any], query: str) -> dict[str, Any]:
    properties = tool_schema.get("properties", {})
    if not isinstance(properties, dict) or "query" not in properties:
        raise GitHubMCPError("GitHub MCP search_issues tool has no query parameter.")

    arguments: dict[str, Any] = {"query": f"{query} is:issue"}
    for parameter in ("per_page", "perPage", "limit"):
        if parameter in properties:
            arguments[parameter] = MAX_ISSUES
            break
    return arguments


def _result_payload(result: Any) -> Any:
    if result.isError:
        details = "; ".join(
            item.text for item in result.content if getattr(item, "type", None) == "text"
        )
        raise GitHubMCPError(f"GitHub MCP issue search failed: {details or 'unknown server error'}")

    if result.structuredContent is not None:
        return result.structuredContent

    for item in result.content:
        if getattr(item, "type", None) != "text":
            continue
        try:
            return json.loads(item.text)
        except json.JSONDecodeError:
            continue
    raise GitHubMCPError("GitHub MCP returned no structured issue search results.")


async def _search_issues(query: str, token: str, server_url: str) -> list[dict[str, Any]]:
    headers = {
        "Authorization": f"Bearer {token}",
        "X-MCP-Toolsets": "issues",
        "X-MCP-Readonly": "true",
    }
    timeout = httpx.Timeout(20.0, read=45.0)
    async with httpx.AsyncClient(headers=headers, timeout=timeout) as http_client:
        async with streamable_http_client(server_url, http_client=http_client) as (
            read_stream,
            write_stream,
            _,
        ):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                available_tools = await session.list_tools()
                search_tool = next(
                    (tool for tool in available_tools.tools if tool.name == "search_issues"),
                    None,
                )
                if search_tool is None:
                    raise GitHubMCPError(
                        "GitHub MCP issues toolset does not expose search_issues."
                    )

                arguments = _search_arguments(search_tool.inputSchema, query)
                result = await session.call_tool("search_issues", arguments)
                return _normalize_issues(_result_payload(result))


def search_github_issues(keywords: list[str]) -> dict[str, Any]:
    """Search public GitHub issues using the official read-only GitHub MCP endpoint."""
    token = os.environ.get("GITHUB_MCP_TOKEN", "").strip()
    if not token:
        raise GitHubMCPError(
            "GITHUB_MCP_TOKEN is not configured; cannot connect to GitHub MCP."
        )

    query = " ".join(keyword.strip() for keyword in keywords if keyword.strip())
    if not query:
        return {"query": "", "source": "github_mcp", "issue_count": 0, "issues": []}

    try:
        issues = asyncio.run(_search_issues(query, token, DEFAULT_GITHUB_MCP_URL))
    except (httpx.HTTPError, McpError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
        raise GitHubMCPError(f"GitHub MCP connection or issue search failed: {exc}") from exc

    return {
        "query": query,
        "source": "github_mcp",
        "issue_count": len(issues),
        "issues": issues,
    }
