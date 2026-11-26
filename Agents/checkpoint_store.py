"""SQLite-backed LangGraph checkpoints with large serialized values stored on disk."""

import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver

import db_logger


CHECKPOINT_FILE_ROOT = db_logger.ROOT_DIR / "pipeline_checkpoints"
EXTERNALIZE_AFTER_BYTES = 32 * 1024
FILE_REFERENCE_TYPE = "local-file-ref"


class FileBackedSerializer:
    """Keep checkpoint values in SQLite small by externalizing large payloads."""

    def __init__(self) -> None:
        self._serializer = JsonPlusSerializer()

    def dumps_typed(self, value: Any) -> tuple[str, bytes]:
        type_name, payload = self._serializer.dumps_typed(value)
        if (
            len(payload) < EXTERNALIZE_AFTER_BYTES
            and not isinstance(value, (dict, list, tuple))
        ):
            return type_name, payload

        CHECKPOINT_FILE_ROOT.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(type_name.encode("utf-8") + b"\0" + payload).hexdigest()
        checkpoint_file = CHECKPOINT_FILE_ROOT / f"{digest}.bin"
        if not checkpoint_file.exists():
            temporary_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=CHECKPOINT_FILE_ROOT,
                    prefix=f".{digest}.",
                    suffix=".tmp",
                    delete=False,
                ) as file:
                    temporary_path = Path(file.name)
                    file.write(payload)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temporary_path, checkpoint_file)
            except Exception:
                if temporary_path and temporary_path.exists():
                    temporary_path.unlink()
                raise

        reference = json.dumps({
            "type": type_name,
            "path": str(checkpoint_file),
        }).encode("utf-8")
        return FILE_REFERENCE_TYPE, reference

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        type_name, payload = data
        if type_name != FILE_REFERENCE_TYPE:
            return self._serializer.loads_typed(data)

        try:
            reference = json.loads(payload.decode("utf-8"))
            checkpoint_file = Path(reference["path"]).resolve()
            checkpoint_root = CHECKPOINT_FILE_ROOT.resolve()
            if checkpoint_file.parent != checkpoint_root or not checkpoint_file.is_file():
                raise ValueError("Checkpoint file path is invalid or missing.")
            stored_payload = checkpoint_file.read_bytes()
            return self._serializer.loads_typed((reference["type"], stored_payload))
        except (KeyError, json.JSONDecodeError, OSError, UnicodeDecodeError, ValueError) as exc:
            raise RuntimeError(f"Unable to load file-backed graph checkpoint: {exc}") from exc


def create_checkpointer() -> tuple[sqlite3.Connection, SqliteSaver]:
    """Open the persistent graph checkpointer; caller keeps the connection alive."""
    db_logger.DB_DIR.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        str(db_logger.DB_PATH),
        timeout=30.0,
        check_same_thread=False,
    )
    connection.execute("PRAGMA busy_timeout = 30000")
    connection.execute("PRAGMA journal_mode = WAL")
    checkpointer = SqliteSaver(connection, serde=FileBackedSerializer())
    checkpointer.setup()
    return connection, checkpointer
