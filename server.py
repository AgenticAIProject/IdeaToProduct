import sys
import os
import json
import uuid
import threading
import io
import zipfile
from pathlib import Path
from http.server import HTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse
from langgraph.types import Command

# Add Agents to path
ROOT_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = ROOT_DIR / "frontend"
sys.path.append(str(ROOT_DIR / "Agents"))

from Agents.State_definition import AgentState
from Agents.graph import graph
from Agents.ReleaseAgent import Release_Agent, sanitize_release_state
import imports as agent_imports
import db_logger

# SQLite stores session metadata and artifact paths; artifact bodies are loaded from disk.
sessions = db_logger.load_all_sessions()
sessions_lock = threading.Lock()


def _without_release_credentials(result: dict | None) -> dict | None:
    if result is None:
        return None
    return sanitize_release_state(result)


def _persist_session_snapshot(session_id: str, result: dict | None = None) -> None:
    sanitized_result = _without_release_credentials(result)
    with sessions_lock:
        session = dict(sessions[session_id])
        if sanitized_result is not None:
            session["result"] = sanitized_result
    if sanitized_result is not None:
        db_logger.save_artifacts(session_id, sanitized_result)
    db_logger.save_session(session_id, session)


def _persist_cancelled_session(session_id: str, result: dict | None = None) -> None:
    with sessions_lock:
        session = sessions[session_id]
        session["is_running"] = False
        session["status"] = "cancelled"
        if result is not None:
            session["result"] = dict(result)
    if result is not None:
        _persist_session_snapshot(session_id, result)
    else:
        db_logger.save_session(session_id, dict(session))


def _session_project_dir(session):
    """Resolve a session's generated directory without allowing paths outside the workspace."""
    result = session.get("result") or {}
    code = result.get("code") or {}
    project_path = result.get("generated_project_path") or code.get("generated_project_path")
    if project_path:
        candidate = Path(project_path)
    else:
        project_id = str(session.get("project_id", ""))
        if not project_id or Path(project_id).name != project_id:
            return None
        candidate = ROOT_DIR / "generated_projects" / project_id

    root = (ROOT_DIR / "generated_projects").resolve()
    if candidate.is_symlink():
        return None
    candidate = candidate.resolve()
    if candidate.parent != root or not candidate.is_dir():
        return None
    return candidate


def list_generated_projects():
    """Return generated project folders and their relative file paths."""
    projects_dir = ROOT_DIR / "generated_projects"
    if not projects_dir.is_dir():
        return []

    projects = []
    ignored_dirs = {".git", "__pycache__", "node_modules", ".venv"}
    for project_dir in projects_dir.iterdir():
        if not project_dir.is_dir() or project_dir.is_symlink():
            continue

        files = []
        for current_dir, child_dirs, filenames in os.walk(project_dir, followlinks=False):
            current_path = Path(current_dir)
            child_dirs[:] = [
                name for name in child_dirs
                if not name.startswith(".")
                and name not in ignored_dirs
                and not (current_path / name).is_symlink()
            ]
            for filename in filenames:
                path = current_path / filename
                if filename.startswith(".") or path.is_symlink() or not path.is_file():
                    continue
                files.append(path.relative_to(project_dir).as_posix())

        projects.append({
            "project_id": project_dir.name,
            "modified_at": project_dir.stat().st_mtime,
            "file_count": len(files),
            "files": sorted(files),
        })

    return sorted(projects, key=lambda project: project["modified_at"], reverse=True)


def run_release_thread(
    session_id: str,
    repo_url: str,
    github_token: str = "",
    commit_message: str = "",
):
    """Run an explicit user-approved release for a completed pipeline session."""
    try:
        with sessions_lock:
            session = sessions[session_id]
            release_state = dict(session.get("result") or {})
            release_state["approval_status"] = "approved"
            release_state["release_repo_url"] = repo_url
            if github_token:
                release_state["release_github_token"] = github_token
            if commit_message:
                release_state["release_commit_message"] = commit_message
            session["is_running"] = True
            session["status"] = "running"
            session["stage"] = "release"
            session["error"] = None
            start_snapshot = dict(session)
        db_logger.save_session(session_id, start_snapshot)

        release_update = Release_Agent(release_state)
        release_state = _without_release_credentials(release_state) or {}
        release_state.pop("release_repo_url", None)
        release_state.pop("release_commit_message", None)
        with sessions_lock:
            release_state.update(release_update)
            session = sessions[session_id]
            session["result"] = release_state
            session["is_running"] = False
            session["stage"] = "release"
            release_result = release_state.get("release") or {}
            if release_result.get("status") == "success":
                session["status"] = "done"
                session["error"] = None
            else:
                session["status"] = "error"
                session["error"] = (
                    release_result.get("error")
                    or release_result.get("reason")
                    or f"GitHub release did not succeed ({release_result.get('status', 'unknown')})."
                )
            release_snapshot = dict(session)
            release_snapshot["result"] = release_state
        _persist_session_snapshot(session_id, release_state)
    except Exception as exc:
        with sessions_lock:
            sessions[session_id]["is_running"] = False
            sessions[session_id]["status"] = "error"
            sessions[session_id]["error"] = str(exc)
            release_snapshot = dict(sessions[session_id])
        db_logger.save_session(session_id, release_snapshot)


def run_pipeline_thread(session_id: str, thread_id: str, resume_input=None, resume_checkpoint=False):
    """Executes or resumes the LangGraph pipeline in a background worker thread."""
    config = {
        "configurable": {"thread_id": thread_id},
        "recursion_limit": 20
    }

    try:
        with sessions_lock:
            session = sessions[session_id]
            cancelled = session.get("cancel_requested")
            if not cancelled:
                session["is_running"] = True
                session["status"] = "running"
                session["error"] = None
                start_snapshot = dict(session)
        if cancelled:
            _persist_cancelled_session(session_id)
            return
        db_logger.save_session(session_id, start_snapshot)

        if resume_checkpoint:
            graph_input = None
        elif resume_input is not None:
            graph_input = resume_input
        else:
            initial_state: AgentState = {
                "project_id": sessions[session_id]["project_id"],
                "user_id": "user_studio",
                "idea": sessions[session_id]["idea"],
                "clarification_questions": [],
                "user_answers": [],
                "clarification_round": 0,
                "requirements": {},
                "requirements_version": 0,
                "github_evidence": [],
                "design": {},
                "design_version": 0,
                "code": {},
                "code_version": 0,
                "generated_project_path": "",
                "test_execution_approval": "pending",
                "docker_access_approval": "pending",
                "test_results": {},
                "test_version": 0,
                "review": {},
                "review_version": 0,
                "documentation": {},
                "documentation_version": 0,
                "token_usage": {},
                "release": {},
                "release_version": 0,
                "current_stage": "requirements",
                "workflow_status": "starting",
                "retry_count": {
                    "requirements": 0,
                    "design": 0,
                    "code": 0,
                    "test": 0,
                    "review": 0
                },
                "approval_status": "pending"
            }
            graph_input = initial_state

        with sessions_lock:
            result = dict(sessions[session_id].get("result") or {})
        approval_request = None
        stream = iter(graph.stream(graph_input, config=config, stream_mode="updates"))
        while True:
            with sessions_lock:
                session = sessions[session_id]
                cancelled = session.get("cancel_requested")
            if cancelled:
                _persist_cancelled_session(session_id, result)
                return

            try:
                update = next(stream)
            except StopIteration:
                break

            if not isinstance(update, dict):
                continue

            interrupts = update.get("__interrupt__")
            if interrupts:
                interrupt_value = interrupts[0].value
                if isinstance(interrupt_value, dict) and interrupt_value.get("type") == "test_execution":
                    approval_request = interrupt_value
                    break

            for node_name, node_update in update.items():
                if not isinstance(node_update, dict):
                    continue
                if "__interrupt__" in node_update:
                    nested_interrupts = node_update["__interrupt__"]
                    if nested_interrupts:
                        interrupt_value = nested_interrupts[0].value
                        if isinstance(interrupt_value, dict) and interrupt_value.get("type") == "test_execution":
                            approval_request = interrupt_value
                            break
                    continue
                result.update(node_update)
                stage = node_update.get("current_stage", node_name)
                workflow_status = node_update.get("workflow_status", "running")
                with sessions_lock:
                    session = sessions[session_id]
                    session["stage"] = stage
                    session["result"] = dict(result)
                    cancelled = session.get("cancel_requested")
                    if workflow_status == "waiting_for_user":
                        session["status"] = "clarification"
                        session["is_running"] = False
                if cancelled:
                    _persist_cancelled_session(session_id, result)
                    return
                _persist_session_snapshot(session_id, result)
                db_logger.log_stage_execution(
                    session_id=session_id,
                    stage=stage,
                    version=int(node_update.get(f"{stage}_version", 1) or 1),
                    status=workflow_status,
                    summary=f"Node {node_name} completed with status {workflow_status}",
                    token_usage=result.get("token_usage", {}).get(stage),
                )
                if stage == "review":
                    review = node_update.get("review") or {}
                    db_logger.log_governance_signoff(
                        session_id=session_id,
                        stage=stage,
                        verdict=str(node_update.get("approval_status", "pending")),
                        score=float(review.get("overall_score", 0) or 0),
                        details={
                            "summary": review.get("summary", ""),
                            "defects": review.get("defects", []),
                        },
                    )
            if approval_request:
                break

        if approval_request:
            checkpoint = graph.get_state(config)
            if checkpoint and isinstance(checkpoint.values, dict):
                result = dict(checkpoint.values)
            result["test_approval_request"] = approval_request
            with sessions_lock:
                session = sessions[session_id]
                session["is_running"] = False
                session["status"] = "approval_required"
                session["stage"] = "test_approval"
                session["result"] = dict(result)
            _persist_session_snapshot(session_id, result)
            return

        checkpoint = graph.get_state(config)
        if checkpoint and isinstance(checkpoint.values, dict):
            result = dict(checkpoint.values)

        if not result:
            raise RuntimeError("Pipeline produced no agent updates.")

        with sessions_lock:
            session = sessions[session_id]
            cancelled = session.get("cancel_requested")
            if not cancelled:
                stage = result.get("current_stage", "documentation")
                workflow_status = result.get("workflow_status", "done")

                if workflow_status == "waiting_for_user":
                    session["status"] = "clarification"
                    session["stage"] = "clarification"
                    session["is_running"] = False
                    session["result"] = result
                elif workflow_status == "failed":
                    session["status"] = "error"
                    session["stage"] = stage
                    session["is_running"] = False
                    session["result"] = result
                    session["error"] = "Pipeline ended with a failed agent stage."
                else:
                    session["status"] = "done"
                    session["stage"] = stage
                    session["is_running"] = False
                    session["result"] = result
        if cancelled:
            _persist_cancelled_session(session_id, result)
            return
        _persist_session_snapshot(session_id, result)

    except Exception as exc:
        with sessions_lock:
            session = sessions[session_id]
            session["is_running"] = False
            if session.get("cancel_requested"):
                session["status"] = "cancelled"
            else:
                session["status"] = "error"
                session["error"] = str(exc)
            failed_result = dict(session.get("result") or {})
        _persist_session_snapshot(session_id, failed_result)


class PipelineServerHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FRONTEND_DIR), **kwargs)

    def end_headers(self):
        if self.path.split("?", 1)[0].endswith((".html", ".js", ".css")):
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        super().end_headers()

    def _send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    def do_OPTIONS(self):
        self.send_response(200)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/sessions/active":
            with sessions_lock:
                active_session = next(
                    (
                        session for session in reversed(list(sessions.values()))
                        if session.get("is_running")
                        or session.get("status") in (
                            "clarification",
                            "approval_required",
                            "interrupted",
                        )
                    ),
                    None,
                )
                payload = {
                    "session": {
                        "session_id": active_session["session_id"],
                        "project_id": active_session.get("project_id"),
                        "is_running": active_session.get("is_running", False),
                        "status": active_session.get("status", "running"),
                        "stage": active_session.get("stage", "requirements"),
                        "error": active_session.get("error"),
                        "idea": active_session.get("idea", ""),
                        "result": active_session.get("result"),
                    } if active_session else None,
                }

            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode("utf-8"))
            return

        if path == "/api/projects":
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"projects": list_generated_projects()}).encode("utf-8"))
            return

        if path.startswith("/api/workspace/"):
            session_id = path.removeprefix("/api/workspace/").strip()
            with sessions_lock:
                session = sessions.get(session_id)
                if session:
                    project_dir = _session_project_dir(session)
                else:
                    project_dir = None

            if not session:
                self.send_response(404)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "Session not found"}).encode("utf-8"))
                return
            if project_dir is None:
                self.send_response(404)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "Generated project is not available"}).encode("utf-8"))
                return

            files = []
            ignored_dirs = {".git", "__pycache__", "node_modules", ".venv"}
            for current_dir, child_dirs, filenames in os.walk(project_dir, followlinks=False):
                current_path = Path(current_dir)
                child_dirs[:] = [
                    name for name in child_dirs
                    if not name.startswith(".")
                    and name not in ignored_dirs
                    and not (current_path / name).is_symlink()
                ]
                for filename in filenames:
                    file_path = current_path / filename
                    if filename.startswith(".") or file_path.is_symlink() or not file_path.is_file():
                        continue
                    try:
                        content = file_path.read_text(encoding="utf-8", errors="replace") if file_path.stat().st_size <= 256_000 else ""
                    except OSError:
                        continue
                    files.append({
                        "path": file_path.relative_to(project_dir).as_posix(),
                        "content": content,
                    })
                    if len(files) >= 500:
                        break
                if len(files) >= 500:
                    break

            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"files": files}).encode("utf-8"))
            return

        if path.startswith("/api/export/"):
            session_id = path.removeprefix("/api/export/").strip()
            with sessions_lock:
                session = sessions.get(session_id)
                project_dir = _session_project_dir(session) if session else None

            if not session or project_dir is None:
                self.send_response(404)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "Generated project is not available"}).encode("utf-8"))
                return

            archive = io.BytesIO()
            ignored_dirs = {".git", "__pycache__", "node_modules", ".venv"}
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zipped:
                for current_dir, child_dirs, filenames in os.walk(project_dir, followlinks=False):
                    current_path = Path(current_dir)
                    child_dirs[:] = [
                        name for name in child_dirs
                        if not name.startswith(".")
                        and name not in ignored_dirs
                        and not (current_path / name).is_symlink()
                    ]
                    for filename in filenames:
                        file_path = current_path / filename
                        if filename.startswith(".") or file_path.is_symlink() or not file_path.is_file():
                            continue
                        zipped.write(file_path, file_path.relative_to(project_dir).as_posix())

            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", 'attachment; filename="generated-project.zip"')
            self.end_headers()
            self.wfile.write(archive.getvalue())
            return

        # Handle /api/models GET — return current model config
        if path == "/api/models":
            env_path = ROOT_DIR / ".env"
            env_models = {}
            if env_path.exists():
                for line in env_path.read_text().splitlines():
                    if line.startswith("MODEL_") and "=" in line:
                        key, _, val = line.partition("=")
                        env_models[key.strip()] = val.strip()
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "models": env_models}).encode("utf-8"))
            return

        # Handle API status polling: /api/status/<session_id>
        if path.startswith("/api/status/"):
            session_id = path.replace("/api/status/", "").strip()
            with sessions_lock:
                session = sessions.get(session_id)
                if not session:
                    self.send_response(404)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "Session not found"}).encode("utf-8"))
                    return

                payload = {
                    "session_id": session_id,
                    "project_id": session.get("project_id"),
                    "is_running": session.get("is_running", False),
                    "status": session.get("status", "running"),
                    "stage": session.get("stage", "requirements"),
                    "error": session.get("error"),
                    "result": _without_release_credentials(session.get("result")),
                }

            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode("utf-8"))
            return

        # Serve frontend index.html for root path
        if path == "/" or not path:
            self.path = "/index.html"

        return super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        content_len = int(self.headers.get("Content-Length", 0))
        body_bytes = self.rfile.read(content_len) if content_len > 0 else b"{}"

        try:
            body = json.loads(body_bytes.decode("utf-8"))
        except Exception:
            body = {}

        if path == "/api/models/runtime":
            models = body.get("models", {})
            if not isinstance(models, dict):
                self.send_response(400)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "error": "models must be an object"}).encode("utf-8"))
                return
            agent_imports.set_runtime_models({
                str(agent): str(model)
                for agent, model in models.items()
            })
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "message": "Runtime models updated"}).encode("utf-8"))
            return

        if path == "/api/start":
            idea = body.get("idea", "").strip()
            if not idea:
                self.send_response(400)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "Idea cannot be empty"}).encode("utf-8"))
                return

            session_id = str(uuid.uuid4())
            project_id = body.get("project_id") or f"proj_{uuid.uuid4().hex[:6]}"
            thread_id = f"thread_{session_id}"

            with sessions_lock:
                sessions[session_id] = {
                    "session_id": session_id,
                    "project_id": project_id,
                    "thread_id": thread_id,
                    "artifact_dir": str(db_logger.ARTIFACT_ROOT / session_id),
                    "project_path": str(ROOT_DIR / "generated_projects" / project_id),
                    "idea": idea,
                    "is_running": True,
                    "status": "running",
                    "stage": "requirements",
                    "error": None,
                    "result": None,
                    "cancel_requested": False,
                }
                session_snapshot = dict(sessions[session_id])
            db_logger.save_session(session_id, session_snapshot)

            worker = threading.Thread(
                target=run_pipeline_thread,
                args=(session_id, thread_id, None),
                daemon=True
            )
            worker.start()

            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "session_id": session_id,
                "project_id": project_id,
                "status": "running"
            }).encode("utf-8"))
            return

        elif path == "/api/stop":
            session_id = body.get("session_id")
            if not session_id:
                self.send_response(400)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "session_id is required"}).encode("utf-8"))
                return

            with sessions_lock:
                session = sessions.get(session_id)
                if not session:
                    self.send_response(404)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "Session not found"}).encode("utf-8"))
                    return
                if not session.get("is_running"):
                    self.send_response(409)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "No execution is running"}).encode("utf-8"))
                    return

                session["cancel_requested"] = True
                session["status"] = "stopping"
                session_snapshot = dict(session)
            db_logger.save_session(session_id, session_snapshot)

            self.send_response(202)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "stopping", "session_id": session_id}).encode("utf-8"))
            return

        elif path == "/api/resume":
            session_id = body.get("session_id")
            with sessions_lock:
                session = sessions.get(session_id)
                if not session:
                    self.send_response(404)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "Session not found"}).encode("utf-8"))
                    return
                if session.get("status") != "interrupted" or session.get("is_running"):
                    self.send_response(409)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "No interrupted pipeline is waiting to resume"}).encode("utf-8"))
                    return

                thread_id = session["thread_id"]
                session["is_running"] = True
                session["status"] = "running"
                session["stage"] = session.get("stage") or "requirements"
                session["error"] = None
                session["cancel_requested"] = False
                session_snapshot = dict(session)

            db_logger.save_session(session_id, session_snapshot)
            worker = threading.Thread(
                target=run_pipeline_thread,
                args=(session_id, thread_id, None, True),
                daemon=True,
            )
            worker.start()
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "resumed", "session_id": session_id}).encode("utf-8"))
            return

        elif path == "/api/answer":
            session_id = body.get("session_id")
            answers = body.get("answers", [])
            skip_clarification = body.get("skip") is True
            if not skip_clarification and not isinstance(answers, list):
                self.send_response(400)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": "answers must be a list"}).encode("utf-8"))
                return

            with sessions_lock:
                session = sessions.get(session_id)
                if not session:
                    self.send_response(404)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "Session not found"}).encode("utf-8"))
                    return

                thread_id = session["thread_id"]
                prev_result = session.get("result") or {}
                prior_answers = prev_result.get("user_answers", [])
                questions = prev_result.get("clarification_questions", [])

                if skip_clarification:
                    collected_answers = [{"skip": True}]
                elif len(answers) != len(questions):
                    self.send_response(400)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "Answer one response for each clarification question"}).encode("utf-8"))
                    return
                else:
                    collected_answers = []
                    for question, answer in zip(questions, answers):
                        if isinstance(question, dict):
                            question_text = str(question.get("question", ""))
                            category = question.get("category", "product")
                            selection_mode = question.get("selection_mode", "single")
                        else:
                            question_text = str(question)
                            category = "product"
                            selection_mode = "single"

                        if isinstance(answer, str):
                            if category == "technology":
                                self.send_response(400)
                                self._send_cors_headers()
                                self.send_header("Content-Type", "application/json")
                                self.end_headers()
                                self.wfile.write(json.dumps({"error": "Select one of the supported implementation stacks"}).encode("utf-8"))
                                return
                            collected_answers.append({
                                "question": question_text,
                                "category": category,
                                "selected_options": [],
                                "details": answer.strip(),
                            })
                            continue

                        if not isinstance(answer, dict):
                            self.send_response(400)
                            self._send_cors_headers()
                            self.send_header("Content-Type", "application/json")
                            self.end_headers()
                            self.wfile.write(json.dumps({"error": "Each answer must be an object"}).encode("utf-8"))
                            return

                        selected_options = answer.get("selected_options", [])
                        details = answer.get("details", "")
                        question_options = question.get("options", []) if isinstance(question, dict) else []
                        if (
                            not isinstance(selected_options, list)
                            or not all(isinstance(option, str) for option in selected_options)
                            or not isinstance(details, str)
                            or (selection_mode == "single" and len(selected_options) > 1)
                            or (
                                category == "technology"
                                and (
                                    len(selected_options) != 1
                                    or selected_options[0] not in question_options
                                    or bool(details.strip())
                                )
                            )
                            or (not selected_options and not details.strip())
                        ):
                            self.send_response(400)
                            self._send_cors_headers()
                            self.send_header("Content-Type", "application/json")
                            self.end_headers()
                            self.wfile.write(json.dumps({"error": "Provide a valid selection or additional details for each question"}).encode("utf-8"))
                            return

                        collected_answers.append({
                            "question": question_text,
                            "category": category,
                            "selected_options": selected_options,
                            "details": details.strip(),
                        })

                resume_input = {
                    "user_answers": prior_answers + collected_answers,
                    "current_stage": "requirements",
                    "workflow_status": "running",
                }
                resume_result = {**prev_result, **resume_input}
                session["result"] = resume_result

                session["is_running"] = True
                session["status"] = "running"
                session["error"] = None
                session["cancel_requested"] = False

            _persist_session_snapshot(session_id, resume_result)
            worker = threading.Thread(
                target=run_pipeline_thread,
                args=(session_id, thread_id, resume_input),
                daemon=True
            )
            worker.start()

            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "resumed", "session_id": session_id}).encode("utf-8"))
            return

        elif path == "/api/test-approval":
            session_id = body.get("session_id")
            allow_tests = body.get("allow_tests")
            allow_docker = body.get("allow_docker")
            if not isinstance(allow_tests, bool) or not isinstance(allow_docker, bool):
                self.send_response(400)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "error": "allow_tests and allow_docker must both be explicit boolean choices"
                }).encode("utf-8"))
                return

            with sessions_lock:
                session = sessions.get(session_id)
                if not session:
                    self.send_response(404)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "Session not found"}).encode("utf-8"))
                    return
                if session.get("status") != "approval_required" or session.get("is_running"):
                    self.send_response(409)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "No test execution approval is pending"}).encode("utf-8"))
                    return

                thread_id = session["thread_id"]
                if session.get("result"):
                    session["result"].pop("test_approval_request", None)
                session["is_running"] = True
                session["status"] = "running"
                session["stage"] = "test_approval"
                session["error"] = None
                session["cancel_requested"] = False

            worker = threading.Thread(
                target=run_pipeline_thread,
                args=(
                    session_id,
                    thread_id,
                    Command(resume={
                        "allow_tests": allow_tests,
                        "allow_docker": allow_docker,
                    }),
                ),
                daemon=True,
            )
            worker.start()

            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "status": "resumed",
                "allow_tests": allow_tests,
                "allow_docker": allow_docker,
                "session_id": session_id,
            }).encode("utf-8"))
            return

        elif path == "/api/release":
            session_id = body.get("session_id")
            repo_url = body.get("repo_url", "")
            github_token = body.get("github_token", "")
            commit_message = body.get("commit_message", "")
            if (
                not isinstance(repo_url, str)
                or not isinstance(github_token, str)
                or not isinstance(commit_message, str)
            ):
                self.send_response(400)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "error": "repo_url, github_token, and commit_message must be strings"
                }).encode("utf-8"))
                return
            repo_url = repo_url.strip()
            github_token = github_token.strip()
            commit_message = commit_message.strip()
            if len(repo_url) > 500 or len(commit_message) > 5000 or len(github_token) > 500:
                self.send_response(400)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "error": "Release fields exceed their maximum allowed length"
                }).encode("utf-8"))
                return
            with sessions_lock:
                session = sessions.get(session_id)
                if not session:
                    self.send_response(404)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "Session not found"}).encode("utf-8"))
                    return
                if session.get("is_running"):
                    self.send_response(409)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "Pipeline is still running"}).encode("utf-8"))
                    return
                result = session.get("result") or {}
                if result.get("approval_status") != "approved":
                    self.send_response(403)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "error": "Release requires an approved quality review"
                    }).encode("utf-8"))
                    return
                if not repo_url:
                    repo_url = os.environ.get("GITHUB_REPO_URL", "")
                if not repo_url:
                    self.send_response(400)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "Repository URL is required"}).encode("utf-8"))
                    return
                if not github_token and not any(
                    os.environ.get(name) for name in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT")
                ):
                    self.send_response(400)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "error": "A GitHub token with repository Contents write access is required to publish."
                    }).encode("utf-8"))
                    return
                session["is_running"] = True
                session["status"] = "running"
                session["stage"] = "release"
                session["error"] = None
                release_snapshot = dict(session)

            db_logger.save_session(session_id, release_snapshot)
            worker = threading.Thread(
                target=run_release_thread,
                args=(session_id, repo_url, github_token, commit_message),
                daemon=True,
            )
            worker.start()
            self.send_response(202)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "release_started", "session_id": session_id}).encode("utf-8"))
            return

        self.send_response(404)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"ok": False, "error": f"Unknown endpoint: {path}"}).encode("utf-8"))


def run_server(port=8000):
    server_address = ("0.0.0.0", port)
    httpd = HTTPServer(server_address, PipelineServerHandler)
    print(f"\n==================================================================")
    print(f"🚀 IdeaToProduct Unified Server running at: http://localhost:{port}")
    print(f"📁 Serving frontend files from: {FRONTEND_DIR}")
    print(f"🔗 Connected to LangGraph SDLC Agentic Pipeline")
    print(f"==================================================================\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server...")
        httpd.server_close()


if __name__ == "__main__":
    run_server()
