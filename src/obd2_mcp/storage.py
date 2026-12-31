"""Local SQLite storage for vehicle diagnostic snapshots and telemetry traces."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path.home() / ".local" / "share" / "obd2-mcp" / "history.db"


def resolve_db_path(db_path: str | Path | None = None) -> Path:
    if db_path is not None:
        return Path(db_path)
    env_path = os.environ.get("OBD2_DB_PATH")
    if env_path:
        return Path(env_path)
    return DEFAULT_DB_PATH


class DiagnosticStore:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.path = resolve_db_path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    label TEXT,
                    vin TEXT,
                    transport TEXT,
                    created_at REAL NOT NULL,
                    summary_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS trace_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL,
                    t_offset_s REAL NOT NULL,
                    pid_name TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_trace_samples_session
                    ON trace_samples(session_id);
                """
            )

    def save_snapshot(
        self,
        summary: dict[str, Any],
        vin: str | None = None,
        transport: str | None = None,
        label: str | None = None,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO sessions (kind, label, vin, transport, created_at, summary_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                ("snapshot", label, vin, transport, time.time(), json.dumps(summary)),
            )
            return int(cur.lastrowid)

    def save_trace(
        self,
        summary: dict[str, Any],
        samples: list[dict[str, Any]],
        vin: str | None = None,
        transport: str | None = None,
        label: str | None = None,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO sessions (kind, label, vin, transport, created_at, summary_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                ("trace", label, vin, transport, time.time(), json.dumps(summary)),
            )
            session_id = int(cur.lastrowid)
            rows = [
                (
                    session_id,
                    float(sample["t"]),
                    str(pid_name),
                    json.dumps(val),
                )
                for sample in samples
                for pid_name, val in sample.get("values", {}).items()
            ]
            if rows:
                conn.executemany(
                    """
                    INSERT INTO trace_samples (session_id, t_offset_s, pid_name, value_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    rows,
                )
            return session_id

    def list_sessions(self, limit: int = 20) -> list[dict[str, Any]]:
        clamped = max(1, min(200, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, kind, label, vin, transport, created_at, summary_json
                FROM sessions
                ORDER BY id DESC
                LIMIT ?
                """,
                (clamped,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            summary = json.loads(row["summary_json"])
            out.append({
                "id": row["id"],
                "kind": row["kind"],
                "label": row["label"],
                "vin": row["vin"],
                "transport": row["transport"],
                "created_at": row["created_at"],
                "preview": {
                    "stored_dtcs": [d["code"] for d in summary.get("dtcs", {}).get("stored", [])]
                    if isinstance(summary.get("dtcs"), dict)
                    else None,
                    "pids": list(summary.get("stats", {}).keys())
                    if row["kind"] == "trace"
                    else None,
                    "sample_count": summary.get("sample_count")
                    if row["kind"] == "trace"
                    else None,
                },
            })
        return out

    def get_session(self, session_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, kind, label, vin, transport, created_at, summary_json
                FROM sessions
                WHERE id = ?
                """,
                (int(session_id),),
            ).fetchone()
            if row is None:
                return None
            result: dict[str, Any] = {
                "id": row["id"],
                "kind": row["kind"],
                "label": row["label"],
                "vin": row["vin"],
                "transport": row["transport"],
                "created_at": row["created_at"],
                "summary": json.loads(row["summary_json"]),
            }
            if row["kind"] == "trace":
                sample_rows = conn.execute(
                    """
                    SELECT t_offset_s, pid_name, value_json
                    FROM trace_samples
                    WHERE session_id = ?
                    ORDER BY id ASC
                    """,
                    (int(session_id),),
                ).fetchall()
                grouped: dict[float, dict[str, Any]] = {}
                for sr in sample_rows:
                    t = float(sr["t_offset_s"])
                    grouped.setdefault(t, {})[sr["pid_name"]] = json.loads(sr["value_json"])
                result["samples"] = [
                    {"t": t, "values": vals} for t, vals in grouped.items()
                ]
            return result
