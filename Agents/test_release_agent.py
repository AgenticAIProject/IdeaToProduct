import subprocess
import sys
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(AGENT_DIR))

import ReleaseAgent as release_agent


def _process(args, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=["git", *args],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def test_missing_repository_is_created_as_private(monkeypatch):
    calls = []

    def fake_request(method, endpoint, token, payload=None):
        assert token == "test-token"
        calls.append((method, endpoint, token, payload))
        if method == "GET" and endpoint == "/repos/octocat/new-project":
            return 404, {"message": "Not Found"}
        if method == "GET" and endpoint == "/user":
            return 200, {"login": "octocat"}
        if method == "POST" and endpoint == "/user/repos":
            return 201, {"private": True}
        raise AssertionError(f"Unexpected GitHub API call: {method} {endpoint}")

    monkeypatch.setattr(release_agent, "_github_api_request", fake_request)

    created = release_agent._ensure_github_repository(
        "https://github.com/octocat/new-project.git",
        "test-token",
    )

    assert created is True
    assert calls[-1] == (
        "POST",
        "/user/repos",
        "test-token",
        {"name": "new-project", "private": True, "auto_init": False},
    )


def test_existing_empty_repository_is_reused(monkeypatch):
    calls = []

    def fake_request(method, endpoint, token, payload=None):
        assert token == "test-token"
        calls.append((method, endpoint))
        if method == "GET" and endpoint == "/repos/octocat/empty":
            return 200, {"default_branch": None}
        if method == "GET" and endpoint == "/repos/octocat/empty/commits?per_page=1":
            return 409, {"message": "Git Repository is empty."}
        raise AssertionError(f"Unexpected GitHub API call: {method} {endpoint} {payload}")

    monkeypatch.setattr(release_agent, "_github_api_request", fake_request)

    created = release_agent._ensure_github_repository(
        "https://github.com/octocat/empty.git",
        "test-token",
    )

    assert created is False
    assert calls == [
        ("GET", "/repos/octocat/empty"),
        ("GET", "/repos/octocat/empty/commits?per_page=1"),
    ]


def test_existing_non_empty_repository_is_not_overwritten(monkeypatch, tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    git_calls = []

    def fake_request(method, endpoint, token, payload=None):
        assert token == "test-token"
        if method == "GET" and endpoint == "/repos/octocat/existing":
            return 200, {"default_branch": "main"}
        if method == "GET" and endpoint == "/repos/octocat/existing/commits?per_page=1":
            return 200, [{"sha": "abc123"}]
        raise AssertionError(f"Unexpected GitHub API call: {method} {endpoint} {payload}")

    monkeypatch.setattr(release_agent, "_github_api_request", fake_request)
    monkeypatch.setattr(
        release_agent,
        "_git",
        lambda project_dir_arg, *args: (
            git_calls.append((project_dir_arg, args)) or _process(args)
        ),
    )

    result = release_agent.Release_Agent({
        "project_id": "project",
        "generated_project_path": str(project_dir),
        "approval_status": "approved",
        "release_repo_url": "octocat/existing",
        "release_github_token": "test-token",
    })

    assert result["release"]["status"] == "failed"
    assert "already has content" in result["release"]["error"]
    assert git_calls == []


def test_release_commits_with_user_message_and_pushes(monkeypatch, tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    git_calls = []

    def fake_git(project_dir_arg, *args, env=None):
        assert project_dir_arg == project_dir
        git_calls.append(args)
        if args == ("push", "-u", "origin", "HEAD"):
            assert env["GIT_CONFIG_KEY_0"] == "http.extraheader"
            assert env["GIT_CONFIG_VALUE_0"].startswith("Authorization: Basic ")
        if args == ("remote", "get-url", "origin"):
            return _process(args, returncode=2, stderr="No such remote")
        if args == ("status", "--short"):
            return _process(args, stdout="A  README.md\n")
        return _process(args)

    def fake_ensure_repository(repo_url, token):
        assert repo_url == "https://github.com/octocat/new-project.git"
        assert token == "test-token"
        return True

    monkeypatch.setattr(release_agent, "_ensure_github_repository", fake_ensure_repository)
    monkeypatch.setattr(release_agent, "_git", fake_git)

    result = release_agent.Release_Agent({
        "project_id": "project",
        "generated_project_path": str(project_dir),
        "approval_status": "approved",
        "release_repo_url": "octocat/new-project",
        "release_github_token": "test-token",
        "release_commit_message": "Add initial generated project",
    })

    assert result["release"]["status"] == "success"
    assert result["release"]["repository_created"] is True
    assert result["release"]["visibility"] == "private"
    assert result["release"]["commit_message"] == "Add initial generated project"
    assert ("commit", "-m", "Add initial generated project") in git_calls
    assert ("push", "-u", "origin", "HEAD") in git_calls


def test_repository_creation_api_failure_is_actionable(monkeypatch, tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    def fake_request(method, endpoint, token, payload=None):
        assert token == "test-token"
        if method == "GET" and endpoint == "/repos/octocat/new-project":
            return 404, {"message": "Not Found"}
        if method == "GET" and endpoint == "/user":
            return 200, {"login": "octocat"}
        if method == "POST" and endpoint == "/user/repos":
            return 403, {"message": "Resource not accessible by personal access token"}
        raise AssertionError(f"Unexpected GitHub API call: {method} {endpoint} {payload}")

    monkeypatch.setattr(release_agent, "_github_api_request", fake_request)
    monkeypatch.setattr(
        release_agent,
        "_git",
        lambda project_dir_arg, *args: pytest.fail(
            f"Git should not run when repository creation fails: {project_dir_arg}, {args}"
        ),
    )

    result = release_agent.Release_Agent({
        "project_id": "project",
        "generated_project_path": str(project_dir),
        "approval_status": "approved",
        "release_repo_url": "octocat/new-project",
        "release_github_token": "test-token",
    })

    assert result["release"]["status"] == "failed"
    assert "create private repositories" in result["release"]["error"]


def test_release_tokens_are_removed_before_state_is_retained():
    state = {
        "release_github_token": "secret",
        "github_token": "secret",
        "release_commit_message": "Initial commit",
    }

    sanitized = release_agent.sanitize_release_state(state)

    assert "release_github_token" not in sanitized
    assert "github_token" not in sanitized
    assert sanitized["release_commit_message"] == "Initial commit"
    assert state["release_github_token"] == "secret"
