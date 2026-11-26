"""SQLite session metadata and on-disk workflow artifact storage."""

import json
import os
import sqlite3
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ROOT_DIR = Path(__file__).resolve().parent.parent
DB_DIR = ROOT_DIR / "logs"
DB_PATH = DB_DIR / "pipeline_audit.db"
ARTIFACT_ROOT = ROOT_DIR / "pipeline_artifacts"
ARTIFACT_FIELDS = (
    "requirements",
    "design",
    "test_results",
    "review",
    "documentation",
    "clarification_questions",
    "user_answers",
    "token_usage",
    "test_approval_request",
    "release",
)
_DB_LOCK = threading.RLock()


class PersistenceError(RuntimeError):
    """Raised when durable session or artifact persistence fails."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_connection() -> sqlite3.Connection:
    DB_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    existing = {
        row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    for column, definition in columns.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _artifact_dir(session_id: str) -> Path:
    directory = (ARTIFACT_ROOT / session_id).resolve()
    root = ARTIFACT_ROOT.resolve()
    if directory.parent != root:
        raise PersistenceError("Session artifact path resolves outside the artifact directory.")
    return directory


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as file:
            temporary_path = Path(file.name)
            json.dump(payload, file, ensure_ascii=False, default=str)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary_path, path)
    except Exception as exc:
        if temporary_path and temporary_path.exists():
            temporary_path.unlink()
        raise PersistenceError(f"Unable to persist artifact file '{path}': {exc}") from exc


def _save_artifact_path(
    conn: sqlite3.Connection,
    session_id: str,
    artifact_name: str,
    file_path: Path,
) -> None:
    conn.execute(
        """
        INSERT INTO session_artifacts (session_id, artifact_name, file_path, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(session_id, artifact_name) DO UPDATE SET
            file_path = excluded.file_path,
            updated_at = excluded.updated_at
        """,
        (session_id, artifact_name, str(file_path), _now()),
    )


def _write_artifacts(
    conn: sqlite3.Connection,
    session_id: str,
    result: dict[str, Any],
) -> dict[str, str]:
    directory = _artifact_dir(session_id)
    directory.mkdir(parents=True, exist_ok=True)
    paths = {}
    for name in ARTIFACT_FIELDS:
        if name not in result:
            continue
        artifact_path = directory / f"{name}.json"
        _atomic_write_json(artifact_path, result[name])
        _save_artifact_path(conn, session_id, name, artifact_path)
        paths[name] = str(artifact_path)
    return paths


def init_db() -> None:
    """Create or migrate the SQLite metadata and artifact-path tables."""
    with _DB_LOCK:
        conn = _get_connection()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS sessions (
                        session_id TEXT PRIMARY KEY,
                        project_id TEXT,
                        idea TEXT,
                        thread_id TEXT,
                        artifact_dir TEXT,
                        project_path TEXT,
                        stage TEXT,
                        status TEXT,
                        error TEXT,
                        approval_status TEXT,
                        test_execution_approval TEXT,
                        docker_access_approval TEXT,
                        created_at TEXT,
                        updated_at TEXT
                    )
                    """
                )
                _ensure_columns(conn, "sessions", {
                    "thread_id": "TEXT",
                    "artifact_dir": "TEXT",
                    "project_path": "TEXT",
                    "error": "TEXT",
                    "test_execution_approval": "TEXT",
                    "docker_access_approval": "TEXT",
                })
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS session_artifacts (
                        session_id TEXT NOT NULL,
                        artifact_name TEXT NOT NULL,
                        file_path TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (session_id, artifact_name),
                        FOREIGN KEY (session_id) REFERENCES sessions(session_id)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS stage_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT NOT NULL,
                        stage TEXT NOT NULL,
                        version INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        summary TEXT NOT NULL DEFAULT '',
                        token_usage_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        FOREIGN KEY (session_id) REFERENCES sessions(session_id)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS governance_audit (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        stage TEXT NOT NULL,
                        verdict TEXT NOT NULL,
                        score REAL,
                        details_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        FOREIGN KEY (session_id) REFERENCES sessions(session_id)
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_status ON sessions(status)")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_stage_logs_session ON stage_logs(session_id)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_governance_session ON governance_audit(session_id)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_artifacts_session ON session_artifacts(session_id)"
                )
            _migrate_legacy_results(conn)
        finally:
            conn.close()


def _migrate_legacy_results(conn: sqlite3.Connection) -> None:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    if "result_json" not in columns:
        return

    rows = conn.execute(
        "SELECT session_id, project_id, thread_id, result_json FROM sessions "
        "WHERE result_json IS NOT NULL AND result_json NOT IN ('', '{}')"
    ).fetchall()
    migrated_ids = []
    for row in rows:
        try:
            result = json.loads(row["result_json"])
        except (json.JSONDecodeError, TypeError) as exc:
            raise PersistenceError(
                f"Legacy session {row['session_id']} has invalid result JSON; migration stopped."
            ) from exc
        if not isinstance(result, dict):
            raise PersistenceError(
                f"Legacy session {row['session_id']} result must be an object; migration stopped."
            )
        _write_artifacts(conn, row["session_id"], result)
        project_path = (
            result.get("generated_project_path")
            or (result.get("code") or {}).get("generated_project_path")
            or ""
        )
        conn.execute(
            """
            UPDATE sessions
            SET thread_id = ?, artifact_dir = ?, project_path = ?
            WHERE session_id = ?
            """,
            (
                row["thread_id"] or f"thread_{row['session_id']}",
                str(_artifact_dir(row["session_id"])),
                str(project_path),
                row["session_id"],
            ),
        )
        migrated_ids.append(row["session_id"])

    if migrated_ids:
        with conn:
            conn.executemany(
                "UPDATE sessions SET result_json = '{}' WHERE session_id = ?",
                [(session_id,) for session_id in migrated_ids],
            )
        conn.execute("VACUUM")


def save_session(session_id: str, data: dict[str, Any]) -> None:
    """Persist session metadata and artifact paths, never artifact contents."""
    now = _now()
    result = data.get("result") or {}
    project_path = (
        data.get("project_path")
        or result.get("generated_project_path")
        or (result.get("code") or {}).get("generated_project_path")
        or ""
    )
    artifact_dir = data.get("artifact_dir") or str(_artifact_dir(session_id))
    approval_status = result.get("approval_status") or data.get("approval_status", "pending")
    values = (
        session_id,
        str(data.get("project_id", "")),
        str(data.get("idea", "")),
        str(data.get("thread_id", "")),
        str(artifact_dir),
        str(project_path),
        str(data.get("stage", "requirements")),
        str(data.get("status", "running")),
        str(data.get("error") or ""),
        str(approval_status),
        str(result.get("test_execution_approval", data.get("test_execution_approval", "pending"))),
        str(result.get("docker_access_approval", data.get("docker_access_approval", "pending"))),
        str(data.get("created_at") or now),
        now,
    )
    with _DB_LOCK:
        conn = _get_connection()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, project_id, idea, thread_id, artifact_dir, project_path,
                        stage, status, error, approval_status, test_execution_approval,
                        docker_access_approval, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        project_id = excluded.project_id,
                        idea = excluded.idea,
                        thread_id = excluded.thread_id,
                        artifact_dir = excluded.artifact_dir,
                        project_path = excluded.project_path,
                        stage = excluded.stage,
                        status = excluded.status,
                        error = excluded.error,
                        approval_status = excluded.approval_status,
                        test_execution_approval = excluded.test_execution_approval,
                        docker_access_approval = excluded.docker_access_approval,
                        updated_at = excluded.updated_at
                    """,
                    values,
                )
        except sqlite3.Error as exc:
            raise PersistenceError(f"Unable to save session metadata: {exc}") from exc
        finally:
            conn.close()


def save_artifacts(session_id: str, result: dict[str, Any]) -> dict[str, str]:
    """Write large workflow outputs to disk and persist only their paths in SQLite."""
    with _DB_LOCK:
        conn = _get_connection()
        try:
            with conn:
                return _write_artifacts(conn, session_id, result)
        except sqlite3.Error as exc:
            raise PersistenceError(f"Unable to save artifact paths: {exc}") from exc
        finally:
            conn.close()


def _read_artifacts(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    result = {}
    rows = conn.execute(
        "SELECT artifact_name, file_path FROM session_artifacts WHERE session_id = ?",
        (session_id,),
    ).fetchall()
    root = ARTIFACT_ROOT.resolve()
    for row in rows:
        path = Path(row["file_path"]).resolve()
        if path.parent != _artifact_dir(session_id) or path.parent.parent != root:
            raise PersistenceError(f"Artifact path for {session_id} escapes its session directory.")
        if not path.is_file():
            raise PersistenceError(f"Session artifact is missing: {path}")
        try:
            result[row["artifact_name"]] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise PersistenceError(f"Unable to load session artifact '{path}': {exc}") from exc
    return result


def _load_project_files(project_path: str) -> list[dict[str, str]]:
    if not project_path:
        return []
    directory = Path(project_path).resolve()
    project_root = (ROOT_DIR / "generated_projects").resolve()
    if directory.parent != project_root or not directory.is_dir():
        return []
    manifest_path = directory / "manifest.json"
    if not manifest_path.is_file():
        return []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PersistenceError(f"Unable to load generated project manifest: {exc}") from exc

    files = []
    for relative_path in manifest.get("files", []):
        unresolved_source = directory / relative_path
        if unresolved_source.is_symlink():
            raise PersistenceError(f"Generated project file is a symlink: {relative_path}")
        source = unresolved_source.resolve()
        if source.parent != directory and directory not in source.parents:
            raise PersistenceError(f"Generated project file path escapes project: {relative_path}")
        if source.is_symlink() or not source.is_file():
            raise PersistenceError(f"Generated project file is missing or unsafe: {relative_path}")
        files.append({
            "path": str(relative_path),
            "content": source.read_text(encoding="utf-8"),
            "description": "",
        })
    return files


def _hydrate_session(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    session = dict(row)
    session.pop("result_json", None)
    session["is_running"] = False
    session["cancel_requested"] = False
    session["result"] = _read_artifacts(conn, session["session_id"])
    project_path = session.get("project_path") or ""
    if project_path:
        session["result"]["generated_project_path"] = project_path
        session["result"]["code"] = {
            "generated_project_path": project_path,
            "files": _load_project_files(project_path),
        }
    session["result"]["current_stage"] = session.get("stage", "requirements")
    session["result"]["approval_status"] = session.get("approval_status", "pending")
    session["result"]["test_execution_approval"] = session.get(
        "test_execution_approval", "pending"
    )
    session["result"]["docker_access_approval"] = session.get(
        "docker_access_approval", "pending"
    )
    session["result"]["workflow_status"] = (
        "waiting_for_user" if session.get("status") == "clarification"
        else "failed" if session.get("status") == "error"
        else "done" if session.get("status") == "done"
        else "running"
    )
    return session


def load_all_sessions() -> dict[str, dict[str, Any]]:
    """Load session metadata and artifact files, marking unfinished runs recoverable."""
    init_db()
    with _DB_LOCK:
        conn = _get_connection()
        try:
            with conn:
                conn.execute(
                    """
                    UPDATE sessions
                    SET status = 'interrupted',
                        error = 'Server restarted while this pipeline was running; resume to continue.'
                    WHERE status = 'running'
                    """
                )
            rows = conn.execute(
                "SELECT * FROM sessions ORDER BY created_at DESC"
            ).fetchall()
            return {
                row["session_id"]: _hydrate_session(conn, row)
                for row in rows
            }
        except sqlite3.Error as exc:
            raise PersistenceError(f"Unable to load persisted sessions: {exc}") from exc
        finally:
            conn.close()


def log_stage_execution(
    session_id: str,
    stage: str,
    version: int,
    status: str,
    summary: str = "",
    token_usage: dict[str, Any] | None = None,
) -> None:
    with _DB_LOCK:
        conn = _get_connection()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO stage_logs (
                        session_id, stage, version, status, summary, token_usage_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id, stage, version, status, summary,
                        json.dumps(token_usage or {}, default=str), _now(),
                    ),
                )
        except sqlite3.Error as exc:
            raise PersistenceError(f"Unable to record stage execution: {exc}") from exc
        finally:
            conn.close()


def log_governance_signoff(
    session_id: str,
    stage: str,
    verdict: str,
    score: float,
    details: dict[str, Any] | None = None,
) -> None:
    with _DB_LOCK:
        conn = _get_connection()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO governance_audit (
                        session_id, event_type, stage, verdict, score, details_json, created_at
                    ) VALUES (?, 'quality_gate_signoff', ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id, stage, verdict, score,
                        json.dumps(details or {}, default=str), _now(),
                    ),
                )
        except sqlite3.Error as exc:
            raise PersistenceError(f"Unable to record governance sign-off: {exc}") from exc
        finally:
            conn.close()
