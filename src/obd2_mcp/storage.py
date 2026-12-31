"""Local SQLite storage for vehicle diagnostic snapshots, telemetry traces, and actuator audits."""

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

                CREATE TABLE IF NOT EXISTS actuator_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    vin TEXT,
                    cal_id TEXT,
                    ecu TEXT,
                    profile_id TEXT,
                    actuator_id TEXT NOT NULL,
                    kind TEXT,
                    mode TEXT NOT NULL,
                    requested_params_json TEXT NOT NULL,
                    applied_params_json TEXT NOT NULL,
                    pre_flight_json TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    abort_reason TEXT,
                    release_status_json TEXT,
                    telemetry_delta_json TEXT,
                    trace_session_id INTEGER,
                    FOREIGN KEY(trace_session_id) REFERENCES sessions(id) ON DELETE SET NULL
                );

                CREATE INDEX IF NOT EXISTS idx_actuator_audit_lookup
                    ON actuator_audit(profile_id, actuator_id, cal_id, created_at);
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

    def save_mode06(
        self,
        mode06_result: dict[str, Any],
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
                ("mode06", label, vin, transport, time.time(), json.dumps(mode06_result)),
            )
            return int(cur.lastrowid)

    def list_sessions(
        self,
        limit: int = 20,
        vin: str | None = None,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        clamped = max(1, min(200, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if vin:
            clauses.append("vin = ?")
            params.append(str(vin))
        if kind:
            clauses.append("kind = ?")
            params.append(str(kind))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(clamped)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, kind, label, vin, transport, created_at, summary_json
                FROM sessions
                {where}
                ORDER BY id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            summary = json.loads(row["summary_json"])
            row_kind = row["kind"]
            preview: dict[str, Any] = {
                "stored_dtcs": [d["code"] for d in summary.get("dtcs", {}).get("stored", [])]
                if isinstance(summary.get("dtcs"), dict)
                else None,
                "pids": list(summary.get("stats", {}).keys())
                if row_kind == "trace"
                else None,
                "sample_count": summary.get("sample_count")
                if row_kind == "trace"
                else None,
            }
            if row_kind == "snapshot":
                preview["pending_dtcs"] = (
                    [d["code"] for d in summary.get("dtcs", {}).get("pending", [])]
                    if isinstance(summary.get("dtcs"), dict)
                    else None
                )
                preview["has_mode06"] = bool(summary.get("mode06"))
                sensors = summary.get("sensors")
                if isinstance(sensors, dict) and sensors:
                    first_ecu = sensors.get("7E8") or next(iter(sensors.values()))
                    preview["sensor_count"] = len(first_ecu) if isinstance(first_ecu, dict) else 0
                else:
                    preview["sensor_count"] = 0
                matched = summary.get("matched_profile")
                preview["vehicle"] = matched.get("name") if isinstance(matched, dict) else None
            elif row_kind == "trace":
                preview["duration_seconds"] = summary.get("duration_seconds")
                preview["trigger"] = summary.get("trigger")
            elif row_kind == "mode06":
                results = summary.get("results") or {}
                test_count = 0
                failed_tests: list[str] = []
                if isinstance(results, dict):
                    for recs in results.values():
                        if not isinstance(recs, list):
                            continue
                        for r in recs:
                            if not isinstance(r, dict):
                                continue
                            test_count += 1
                            if r.get("passed") is False:
                                label_parts = [
                                    f"{r.get('mid', '')}/{r.get('tid', '')}".strip("/"),
                                    str(r.get("mid_name") or "").strip(),
                                ]
                                failed_tests.append(" ".join(p for p in label_parts if p))
                preview["test_count"] = test_count
                preview["failed_count"] = len(failed_tests)
                preview["failed_tests"] = failed_tests
            out.append({
                "id": row["id"],
                "kind": row_kind,
                "label": row["label"],
                "vin": row["vin"],
                "transport": row["transport"],
                "created_at": row["created_at"],
                "preview": preview,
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

    def save_actuator_audit(
        self,
        *,
        actuator_id: str,
        outcome: str,
        mode: str = "execute",
        kind: str | None = "io_control",
        ecu: str | None = None,
        vin: str | None = None,
        cal_id: str | None = None,
        profile_id: str | None = None,
        requested_params: dict[str, Any] | None = None,
        applied_params: dict[str, Any] | None = None,
        pre_flight: dict[str, Any] | None = None,
        abort_reason: str | None = None,
        release_status: dict[str, Any] | None = None,
        telemetry_delta: dict[str, Any] | None = None,
        trace_session_id: int | None = None,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO actuator_audit (
                    created_at, vin, cal_id, ecu, profile_id, actuator_id,
                    kind, mode, requested_params_json, applied_params_json,
                    pre_flight_json, outcome, abort_reason, release_status_json,
                    telemetry_delta_json, trace_session_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(),
                    vin,
                    cal_id,
                    ecu,
                    profile_id,
                    str(actuator_id),
                    kind,
                    str(mode),
                    json.dumps(requested_params or {}),
                    json.dumps(applied_params or {}),
                    json.dumps(pre_flight or {}),
                    str(outcome),
                    abort_reason,
                    json.dumps(release_status) if release_status is not None else None,
                    json.dumps(telemetry_delta) if telemetry_delta is not None else None,
                    trace_session_id,
                ),
            )
            return int(cur.lastrowid)

    def _row_to_audit(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "vin": row["vin"],
            "cal_id": row["cal_id"],
            "ecu": row["ecu"],
            "profile_id": row["profile_id"],
            "actuator_id": row["actuator_id"],
            "kind": row["kind"],
            "mode": row["mode"],
            "requested_params": json.loads(row["requested_params_json"]),
            "applied_params": json.loads(row["applied_params_json"]),
            "pre_flight": json.loads(row["pre_flight_json"]),
            "outcome": row["outcome"],
            "abort_reason": row["abort_reason"],
            "release_status": (
                json.loads(row["release_status_json"])
                if row["release_status_json"] is not None
                else None
            ),
            "telemetry_delta": (
                json.loads(row["telemetry_delta_json"])
                if row["telemetry_delta_json"] is not None
                else None
            ),
            "trace_session_id": row["trace_session_id"],
        }

    def get_actuator_audit(self, audit_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM actuator_audit WHERE id = ?",
                (int(audit_id),),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_audit(row)

    def list_actuator_audits(
        self,
        limit: int = 20,
        actuator_id: str | None = None,
        outcome: str | None = None,
    ) -> list[dict[str, Any]]:
        clamped = max(1, min(200, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if actuator_id:
            clauses.append("actuator_id = ?")
            params.append(str(actuator_id))
        if outcome:
            clauses.append("outcome = ?")
            params.append(str(outcome))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(clamped)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM actuator_audit {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_audit(row) for row in rows]

    def has_recent_dry_run(
        self,
        profile_id: str,
        actuator_id: str,
        cal_id: str | None = None,
        max_age_s: float = 1800.0,
    ) -> bool:
        cutoff = time.time() - max(1.0, float(max_age_s))
        with self._connect() as conn:
            if cal_id:
                row = conn.execute(
                    """
                    SELECT 1 FROM actuator_audit
                    WHERE profile_id = ?
                      AND actuator_id = ?
                      AND UPPER(COALESCE(cal_id, '')) = UPPER(?)
                      AND mode = 'dry_run'
                      AND outcome = 'dry_run'
                      AND created_at >= ?
                    LIMIT 1
                    """,
                    (str(profile_id), str(actuator_id), str(cal_id), cutoff),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT 1 FROM actuator_audit
                    WHERE profile_id = ?
                      AND actuator_id = ?
                      AND mode = 'dry_run'
                      AND outcome = 'dry_run'
                      AND created_at >= ?
                    LIMIT 1
                    """,
                    (str(profile_id), str(actuator_id), cutoff),
                ).fetchone()
        return row is not None

    def count_recent_actuator_ok(
        self,
        actuator_id: str,
        window_s: float,
        vin: str | None = None,
    ) -> int:
        cutoff = time.time() - max(1.0, float(window_s))
        with self._connect() as conn:
            if vin:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM actuator_audit
                    WHERE actuator_id = ?
                      AND vin = ?
                      AND mode IN ('execute', 'verify_3')
                      AND outcome = 'ok'
                      AND created_at >= ?
                    """,
                    (str(actuator_id), str(vin), cutoff),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM actuator_audit
                    WHERE actuator_id = ?
                      AND mode IN ('execute', 'verify_3')
                      AND outcome = 'ok'
                      AND created_at >= ?
                    """,
                    (str(actuator_id), cutoff),
                ).fetchone()
        return int(row["cnt"]) if row else 0
