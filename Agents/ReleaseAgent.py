import os
import subprocess
import base64
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import httpx

try:
    from State_definition import AgentState
except ModuleNotFoundError:  # pragma: no cover - package import fallback
    from Agents.State_definition import AgentState


def _git(
    project_dir: Path,
    *args: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
            env={
                **os.environ,
                **(env or {}),
                "GIT_TERMINAL_PROMPT": "0",
            },
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git {' '.join(args[:2])} timed out after 120 seconds") from exc


def _normalize_github_repo_url(value: str) -> str:
    """Accept owner/repo, HTTPS, or SSH GitHub remotes and return HTTPS clone URL."""
    repo = value.strip()
    if not repo:
        raise ValueError("Repository URL is required.")

    if repo.startswith("git@github.com:"):
        repo = f"https://github.com/{repo.removeprefix('git@github.com:')}"
    elif "://" not in repo:
        if repo.count("/") == 1:
            repo = f"https://github.com/{repo}"
        else:
            raise ValueError("Enter a GitHub URL or owner/repo.")

    parsed = urlsplit(repo)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname != "github.com"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Repository must be a GitHub URL without embedded credentials.")

    parts = parsed.path.strip("/").removesuffix(".git").split("/")
    if (
        len(parts) != 2
        or any(not part or part in {".", ".."} for part in parts)
        or any(not all(char.isalnum() or char in "-_." for char in part) for part in parts)
    ):
        raise ValueError("Enter a GitHub repository URL in the form owner/repo.")

    owner, name = parts
    return f"https://github.com/{owner}/{name}.git"


def _next_release_version(state: AgentState) -> int:
    return cast(int, state.get("release_version", 0)) + 1


def sanitize_release_state(state: dict[str, Any]) -> dict[str, Any]:
    """Return a release state safe to retain or send back to the browser."""
    sanitized = dict(state)
    sanitized.pop("release_github_token", None)
    sanitized.pop("github_token", None)
    return sanitized


def _github_api_request(
    method: str,
    endpoint: str,
    token: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    try:
        response = httpx.request(
            method,
            f"https://api.github.com{endpoint}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "IdeaToProduct-Release-Agent",
            },
            json=payload,
            timeout=20.0,
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Unable to connect to GitHub: {exc}") from exc

    try:
        response_data = response.json()
    except ValueError:
        response_data = {}
    return response.status_code, response_data


def _repository_has_commits(endpoint: str, token: str) -> bool:
    status, commits = _github_api_request("GET", f"{endpoint}/commits?per_page=1", token)
    if status == 409:
        return False
    if status != 200 or not isinstance(commits, list):
        message = (
            commits.get("message", "GitHub could not check repository contents.")
            if isinstance(commits, dict)
            else "GitHub returned an invalid repository contents response."
        )
        raise RuntimeError(f"GitHub repository content check failed (HTTP {status}): {message}")
    return bool(commits)


def _ensure_github_repository(repo_url: str, token: str) -> bool:
    """Create a private repository if absent; reuse only an empty existing repository."""
    parsed = urlsplit(repo_url)
    owner, repository_name = parsed.path.strip("/").removesuffix(".git").split("/")
    endpoint = f"/repos/{owner}/{repository_name}"

    status, repository = _github_api_request("GET", endpoint, token)
    if status == 200:
        if _repository_has_commits(endpoint, token):
            raise RuntimeError(
                f"GitHub repository {owner}/{repository_name} already has content. "
                "Choose an empty repository to avoid overwriting existing work."
            )
        return False
    if status != 404:
        message = repository.get("message", "GitHub could not check the repository.")
        raise RuntimeError(f"GitHub repository check failed (HTTP {status}): {message}")

    user_status, user = _github_api_request("GET", "/user", token)
    if user_status != 200 or not user.get("login"):
        message = user.get("message", "GitHub could not identify the token owner.")
        raise RuntimeError(f"GitHub authentication failed (HTTP {user_status}): {message}")

    if str(user["login"]).casefold() == owner.casefold():
        create_endpoint = "/user/repos"
    else:
        create_endpoint = f"/orgs/{owner}/repos"

    create_status, created = _github_api_request(
        "POST",
        create_endpoint,
        token,
        {"name": repository_name, "private": True, "auto_init": False},
    )
    if create_status in {201, 202}:
        return True

    if create_status == 422:
        # Another request may have created the repository after the initial lookup.
        check_status, _ = _github_api_request("GET", endpoint, token)
        if check_status == 200:
            if _repository_has_commits(endpoint, token):
                raise RuntimeError(
                    f"GitHub repository {owner}/{repository_name} already has content. "
                    "Choose an empty repository to avoid overwriting existing work."
                )
            return False

    message = created.get("message", "GitHub could not create the repository.")
    raise RuntimeError(
        f"GitHub repository creation failed (HTTP {create_status}): {message}. "
        "The token must be allowed to create private repositories for this owner."
    )


def Release_Agent(state: AgentState) -> dict:
    """
    Release Agent (Stage 7):
    - Requires the project to be approval_status == "approved".
    - Creates a private GitHub repository when the requested target is absent.
    - Pushes the generated project folder to GitHub after explicit user approval.
    """
    print("\nRelease Agent preparing approved project for GitHub...")

    approval_status = state.get("approval_status", "pending")
    if approval_status != "approved":
        return {
            "release": {
                "status": "blocked",
                "reason": "Release requires user approval. Current approval_status is not 'approved'.",
            },
            "release_version": _next_release_version(state),
            "current_stage": "release",
            "workflow_status": "blocked_by_governance",
        }

    project_id = state.get("project_id") or "project"
    generated_project_path = state.get("generated_project_path")
    project_dir = Path(generated_project_path) if generated_project_path else None
    if project_dir is None or not project_dir.exists():
        project_dir = Path(__file__).resolve().parent.parent / "generated_projects" / project_id

    if not project_dir.exists():
        return {
            "release": {
                "status": "not_found",
                "reason": f"Generated project folder does not exist: {project_dir}",
            },
            "release_version": _next_release_version(state),
            "current_stage": "release",
            "workflow_status": "failed",
        }

    github_token = (
        str(state.get("release_github_token", "")).strip()
        or os.environ.get("GITHUB_TOKEN")
        or os.environ.get("GH_TOKEN")
        or os.environ.get("GITHUB_PAT")
    )
    has_credentials = bool(github_token)

    if not has_credentials:
        print(f"  [Release Agent] GitHub credentials (GITHUB_TOKEN) not present. Keeping project folder on disk at: {project_dir}")
        return {
            "release": {
                "status": "kept_local",
                "reason": "GitHub credentials not present. Project preserved on disk.",
                "project_id": project_id,
                "project_path": str(project_dir),
                "deleted_from_disk": False,
                "pushed_to_github": False,
            },
            "release_version": _next_release_version(state),
            "current_stage": "release",
            "workflow_status": "released_local",
        }

    requested_repo_url = state.get("release_repo_url")
    repo_url = (
        str(requested_repo_url).strip()
        if requested_repo_url
        else os.environ.get("GITHUB_REPO_URL")
        or os.environ.get("GITHUB_REMOTE_URL")
        or "https://github.com/ShivarajChougala15/temp.git"
    )
    try:
        repo_url = _normalize_github_repo_url(repo_url)
        repository_created = _ensure_github_repository(repo_url, github_token)
        if not (project_dir / ".git").exists():
            init_result = _git(project_dir, "init")
            if init_result.returncode != 0:
                raise RuntimeError(f"git init failed: {init_result.stderr.strip()}")

        config_name = _git(project_dir, "config", "user.name", "IdeaToProduct Bot")
        config_email = _git(project_dir, "config", "user.email", "bot@ideatoproduct.local")
        if config_name.returncode != 0 or config_email.returncode != 0:
            raise RuntimeError("git config failed")

        remote_check = _git(project_dir, "remote", "get-url", "origin")
        if remote_check.returncode == 0:
            set_result = _git(project_dir, "remote", "set-url", "origin", repo_url)
            if set_result.returncode != 0:
                raise RuntimeError(f"git remote set-url failed: {set_result.stderr.strip()}")
        else:
            add_result = _git(project_dir, "remote", "add", "origin", repo_url)
            if add_result.returncode != 0:
                raise RuntimeError(f"git remote add failed: {add_result.stderr.strip()}")

        add_result = _git(project_dir, "add", ".")
        if add_result.returncode != 0:
            raise RuntimeError(f"git add failed: {add_result.stderr.strip()}")

        status_result = _git(project_dir, "status", "--short")
        if status_result.stdout.strip():
            commit_message = (
                str(state.get("release_commit_message", "")).strip()
                or "Release approved project"
            )
            commit_result = _git(project_dir, "commit", "-m", commit_message)
            if commit_result.returncode != 0:
                raise RuntimeError(f"git commit failed: {commit_result.stderr.strip() or commit_result.stdout.strip()}")

        push_args = ["push", "-u", "origin", "HEAD"]
        push_env = None
        if github_token and repo_url.startswith("https://"):
            credentials = base64.b64encode(
                f"x-access-token:{github_token}".encode("utf-8")
            ).decode("ascii")
            push_env = {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraheader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {credentials}",
            }
        push_result = _git(project_dir, *push_args, env=push_env)
        if push_result.returncode != 0:
            push_error = push_result.stderr.strip() or push_result.stdout.strip()
            if "authentication failed" in push_error.lower() or "403" in push_error:
                raise RuntimeError(
                    "GitHub rejected the token. Check that it is valid, has permission to create "
                    "a private repository and write repository contents, and is authorized for "
                    "the selected organization."
                )
            raise RuntimeError(f"git push failed: {push_error}")

        print(f"  [Release Agent] Successfully pushed project to GitHub: {repo_url}")

        return {
            "release": {
                "status": "success",
                "project_id": project_id,
                "project_path": str(project_dir),
                "remote_url": repo_url,
                "repository_created": repository_created,
                "visibility": "private",
                "commit_message": commit_message if status_result.stdout.strip() else "",
                "deleted_from_disk": False,
                "pushed_to_github": True,
            },
            "release_version": _next_release_version(state),
            "current_stage": "release",
            "workflow_status": "released",
        }

    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"  [Release Agent] Git release failed: {exc}. Preserving project files on disk at: {project_dir}")
        return {
            "release": {
                "status": "failed",
                "project_id": project_id,
                "project_path": str(project_dir),
                "remote_url": repo_url,
                "repository_created": locals().get("repository_created", False),
                "deleted_from_disk": False,
                "error": str(exc),
            },
            "release_version": _next_release_version(state),
            "current_stage": "release",
            "workflow_status": "failed",
        }
