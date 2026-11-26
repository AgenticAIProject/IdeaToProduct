import json
import sqlite3
import sys
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, StateGraph

AGENT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(AGENT_DIR))

import db_logger
import checkpoint_store


def _use_temporary_storage(monkeypatch, tmp_path):
    database_dir = tmp_path / "logs"
    monkeypatch.setattr(db_logger, "DB_DIR", database_dir)
    monkeypatch.setattr(db_logger, "DB_PATH", database_dir / "pipeline_audit.db")
    monkeypatch.setattr(db_logger, "ARTIFACT_ROOT", tmp_path / "pipeline_artifacts")
    monkeypatch.setattr(checkpoint_store, "CHECKPOINT_FILE_ROOT", tmp_path / "pipeline_checkpoints")


def test_session_artifacts_are_saved_as_files_and_hydrated(monkeypatch, tmp_path):
    _use_temporary_storage(monkeypatch, tmp_path)
    db_logger.init_db()
    session_id = "session-1"
    requirements = {"problem_statement": "Keep workflow artifacts out of SQLite."}

    db_logger.save_session(session_id, {
        "project_id": "project-1",
        "idea": "A persistence test",
        "status": "done",
    })
    db_logger.save_artifacts(session_id, {"requirements": requirements})

    with sqlite3.connect(db_logger.DB_PATH) as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(sessions)")
        }
        artifact_path = connection.execute(
            "SELECT file_path FROM session_artifacts "
            "WHERE session_id = ? AND artifact_name = ?",
            (session_id, "requirements"),
        ).fetchone()[0]

    assert "result_json" not in columns
    assert Path(artifact_path).read_text(encoding="utf-8") == json.dumps(requirements)
    assert db_logger.load_all_sessions()[session_id]["result"]["requirements"] == requirements


def test_legacy_result_json_is_migrated_to_artifact_files(monkeypatch, tmp_path):
    _use_temporary_storage(monkeypatch, tmp_path)
    db_logger.DB_DIR.mkdir(parents=True)
    legacy_result = {"requirements": {"problem_statement": "Migrated"}}
    with sqlite3.connect(db_logger.DB_PATH) as connection:
        connection.execute(
            """
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                project_id TEXT,
                idea TEXT,
                stage TEXT,
                status TEXT,
                approval_status TEXT,
                created_at TEXT,
                updated_at TEXT,
                result_json TEXT
            )
            """
        )
        connection.execute(
            """
            INSERT INTO sessions (
                session_id, project_id, idea, stage, status, approval_status,
                created_at, updated_at, result_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "legacy-1", "project-legacy", "Legacy idea", "requirements", "done",
                "pending", "2024-01-01", "2024-01-01", json.dumps(legacy_result),
            ),
        )

    db_logger.init_db()

    with sqlite3.connect(db_logger.DB_PATH) as connection:
        stored_result = connection.execute(
            "SELECT result_json FROM sessions WHERE session_id = ?",
            ("legacy-1",),
        ).fetchone()[0]

    session = db_logger.load_all_sessions()["legacy-1"]
    assert stored_result == "{}"
    assert "result_json" not in session
    assert session["result"]["requirements"] == legacy_result["requirements"]


class CheckpointState(TypedDict):
    requirements: dict[str, str]
    status: str


def test_sqlite_checkpointer_round_trips_structured_values_from_files(monkeypatch, tmp_path):
    _use_temporary_storage(monkeypatch, tmp_path)
    connection, checkpointer = checkpoint_store.create_checkpointer()
    try:
        builder = StateGraph(CheckpointState)
        builder.add_node("complete", lambda state: {"status": f"{state['status']}-done"})
        builder.set_entry_point("complete")
        builder.add_edge("complete", END)
        graph = builder.compile(checkpointer=checkpointer)
        config = {"configurable": {"thread_id": "persistence-test"}}
        requirements = {"summary": "Persist structured checkpoint values on disk."}

        result = graph.invoke(
            {"requirements": requirements, "status": "pending"},
            config=config,
        )

        assert result["status"] == "pending-done"
        assert graph.get_state(config).values["requirements"] == requirements
        checkpoint_files = list(checkpoint_store.CHECKPOINT_FILE_ROOT.glob("*.bin"))
        assert checkpoint_files
    finally:
        connection.close()
