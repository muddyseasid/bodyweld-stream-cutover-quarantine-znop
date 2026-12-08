"""SQLite WAL backing store for welding specs, VIN sessions, and release ledger."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .contracts import (
    DefectRuleSpec,
    IdempotencyConflictError,
    OptimisticLockError,
    PersistedQuarantineRow,
    ProcessSpecProfile,
    ReleaseOrderRecord,
    SessionState,
    SpecNotFoundError,
    StaleSpecCommitError,
    StationSessionRecord,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _default_spec_payloads() -> list[tuple[str, int, int, dict[str, Any]]]:
    base_rules = {
        "BW-COLD-01": DefectRuleSpec("BW-COLD-01", "虚焊/冷焊", "CRITICAL", "HOLD_LINE").to_dict(),
        "BW-BURN-02": DefectRuleSpec("BW-BURN-02", "烧穿/焊穿", "CRITICAL", "HOLD_LINE").to_dict(),
        "BW-SPAT-03": DefectRuleSpec("BW-SPAT-03", "表面飞溅", "COSMETIC", "ADVISORY_LOG", False, 3).to_dict(),
        "BW-MISS-04": DefectRuleSpec("BW-MISS-04", "漏焊/缺焊点", "CRITICAL", "HOLD_LINE").to_dict(),
        "BW-EDGE-05": DefectRuleSpec("BW-EDGE-05", "焊点偏边", "MAJOR", "REWORK_SPOT_ADD").to_dict(),
        "BW-INDENT-06": DefectRuleSpec("BW-INDENT-06", "压痕超深", "MAJOR", "REWORK_TIG").to_dict(),
        "BW-CRACK-07": DefectRuleSpec("BW-CRACK-07", "焊核裂纹", "CRITICAL", "SCRAP_SHELL").to_dict(),
        "BW-SHIFT-08": DefectRuleSpec("BW-SHIFT-08", "焊点偏移", "MINOR", "REWORK_POLISH", False, 1).to_dict(),
        "BW-MARK-09": DefectRuleSpec("BW-MARK-09", "电极压印痕迹", "COSMETIC", "ADVISORY_LOG", False, 4).to_dict(),
    }
    strict_rules = dict(base_rules)
    strict_rules["BW-MARK-09"] = DefectRuleSpec(
        "BW-MARK-09", "电极压印痕迹(旧版停用)", "MINOR", "REWORK_POLISH", True, 0
    ).to_dict()
    strict_rules["BW-HAZ-10"] = DefectRuleSpec(
        "BW-HAZ-10", "热影响区脆裂", "CRITICAL", "HOLD_LINE", False, 0
    ).to_dict()
    strict_rules["BW-SPAT-03"] = DefectRuleSpec(
        "BW-SPAT-03", "表面飞溅", "COSMETIC", "ADVISORY_LOG", False, 2
    ).to_dict()

    spec_2025 = {
        "allowed_zones": ["A_PILLAR", "B_PILLAR", "ROCKER_SILL", "FLOOR_PAN", "ROOF_RAIL", "DOOR_RING", "DASH_CROSS"],
        "min_nugget_mm_by_zone": {
            "A_PILLAR": 4.2,
            "B_PILLAR": 4.2,
            "ROCKER_SILL": 4.0,
            "FLOOR_PAN": 3.8,
            "ROOF_RAIL": 3.8,
            "DOOR_RING": 4.0,
            "DASH_CROSS": 3.8,
        },
        "max_sheet_gap_mm": 0.45,
        "max_indentation_pct": 30.0,
        "min_force_n": 1800.0,
        "max_force_n": 6500.0,
        "defect_rules": base_rules,
    }
    spec_2026 = {
        "allowed_zones": ["A_PILLAR", "B_PILLAR", "ROCKER_SILL", "FLOOR_PAN", "ROOF_RAIL", "DOOR_RING", "DASH_CROSS"],
        "min_nugget_mm_by_zone": {
            "A_PILLAR": 4.6,
            "B_PILLAR": 4.5,
            "ROCKER_SILL": 4.3,
            "FLOOR_PAN": 4.0,
            "ROOF_RAIL": 4.0,
            "DOOR_RING": 4.3,
            "DASH_CROSS": 4.0,
        },
        "max_sheet_gap_mm": 0.35,
        "max_indentation_pct": 25.0,
        "min_force_n": 2100.0,
        "max_force_n": 6200.0,
        "defect_rules": strict_rules,
    }
    return [
        ("GBW-2025.1", 1, 0, spec_2025),
        ("GBW-2026.1", 2, 1, spec_2026),
    ]


class WeldSessionStore:
    """Thread-safe SQLite WAL repository for specs, VIN sessions, and releases."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._spec_cache: dict[str, ProcessSpecProfile] = {}
        self._active_spec_cache: ProcessSpecProfile | None = None
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()
        self._init_schema()
        self._seed_default_specs()

    def _configure_pragmas(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA busy_timeout=5000;")

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS process_specs (
                    spec_version TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    is_active INTEGER NOT NULL,
                    rules_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS spec_meta (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    active_spec_version TEXT NOT NULL,
                    lock_revision INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS vin_sessions (
                    vin TEXT PRIMARY KEY,
                    station_id TEXT NOT NULL,
                    bound_spec_version TEXT NOT NULL,
                    bound_lock_revision INTEGER NOT NULL,
                    bytes_consumed INTEGER NOT NULL DEFAULT 0,
                    chars_consumed INTEGER NOT NULL DEFAULT 0,
                    tickets_committed INTEGER NOT NULL DEFAULT 0,
                    tickets_quarantined INTEGER NOT NULL DEFAULT 0,
                    session_revision INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS release_ledger (
                    idempotency_key TEXT PRIMARY KEY,
                    release_id TEXT NOT NULL UNIQUE,
                    vin TEXT NOT NULL,
                    station_id TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    spec_version TEXT NOT NULL,
                    spec_revision INTEGER NOT NULL,
                    decision TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    defect_codes_json TEXT NOT NULL,
                    conflicts_json TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_release_vin ON release_ledger(vin);
                CREATE TABLE IF NOT EXISTS quarantine_records (
                    quarantine_id TEXT PRIMARY KEY,
                    vin TEXT NOT NULL,
                    station_id TEXT NOT NULL,
                    spec_version TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    start_char INTEGER NOT NULL,
                    end_char INTEGER NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    raw_excerpt TEXT NOT NULL,
                    recovered INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_quarantine_vin ON quarantine_records(vin);
                """
            )

    def _seed_default_specs(self) -> None:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM process_specs").fetchone()
            if row and int(row["c"]) > 0:
                return
            now = _utc_now()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                active_ver = "GBW-2026.1"
                for ver, rev, active, payload in _default_spec_payloads():
                    self._conn.execute(
                        """
                        INSERT INTO process_specs (spec_version, revision, is_active, rules_json, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (ver, rev, active, json.dumps(payload, ensure_ascii=False, sort_keys=True), now),
                    )
                    if active:
                        active_ver = ver
                self._conn.execute(
                    """
                    INSERT INTO spec_meta (singleton, active_spec_version, lock_revision, updated_at)
                    VALUES (1, ?, 1, ?)
                    """,
                    (active_ver, now),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _row_to_profile(self, row: sqlite3.Row, lock_revision: int) -> ProcessSpecProfile:
        data = json.loads(row["rules_json"])
        rules = {k: DefectRuleSpec.from_dict(v) for k, v in data["defect_rules"].items()}
        return ProcessSpecProfile(
            spec_version=str(row["spec_version"]),
            revision=int(row["revision"]),
            is_active=bool(row["is_active"]),
            lock_revision=lock_revision,
            allowed_zones=tuple(data["allowed_zones"]),
            min_nugget_mm_by_zone={k: float(v) for k, v in data["min_nugget_mm_by_zone"].items()},
            max_sheet_gap_mm=float(data["max_sheet_gap_mm"]),
            max_indentation_pct=float(data["max_indentation_pct"]),
            min_force_n=float(data["min_force_n"]),
            max_force_n=float(data["max_force_n"]),
            defect_rules=rules,
            updated_at=str(row["updated_at"]),
        )

    def get_active_spec(self) -> ProcessSpecProfile:
        with self._lock:
            if self._active_spec_cache is not None:
                return self._active_spec_cache
            meta = self._conn.execute(
                "SELECT active_spec_version, lock_revision FROM spec_meta WHERE singleton = 1"
            ).fetchone()
            if meta is None:
                raise SpecNotFoundError("Active process spec metadata missing")
            row = self._conn.execute(
                "SELECT * FROM process_specs WHERE spec_version = ?",
                (meta["active_spec_version"],),
            ).fetchone()
            if row is None:
                raise SpecNotFoundError(f"Spec {meta['active_spec_version']} not found")
            profile = self._row_to_profile(row, int(meta["lock_revision"]))
            self._active_spec_cache = profile
            self._spec_cache[profile.spec_version] = profile
            return profile

    def get_spec(self, spec_version: str) -> ProcessSpecProfile:
        with self._lock:
            cached = self._spec_cache.get(spec_version)
            if cached is not None:
                return cached
            meta = self._conn.execute("SELECT lock_revision FROM spec_meta WHERE singleton = 1").fetchone()
            lock_rev = int(meta["lock_revision"]) if meta else 0
            row = self._conn.execute(
                "SELECT * FROM process_specs WHERE spec_version = ?",
                (spec_version,),
            ).fetchone()
            if row is None:
                raise SpecNotFoundError(f"Unknown process spec version: {spec_version}")
            profile = self._row_to_profile(row, lock_rev)
            self._spec_cache[spec_version] = profile
            return profile

    def list_specs(self) -> list[ProcessSpecProfile]:
        with self._lock:
            meta = self._conn.execute("SELECT lock_revision FROM spec_meta WHERE singleton = 1").fetchone()
            lock_rev = int(meta["lock_revision"]) if meta else 0
            rows = self._conn.execute("SELECT * FROM process_specs ORDER BY revision ASC").fetchall()
            return [self._row_to_profile(r, lock_rev) for r in rows]

    def register_spec(
        self,
        spec_version: str,
        rules_payload: dict[str, Any],
        activate: bool = False,
        expected_lock_revision: int | None = None,
    ) -> ProcessSpecProfile:
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                max_rev_row = self._conn.execute("SELECT COALESCE(MAX(revision), 0) AS m FROM process_specs").fetchone()
                next_rev = int(max_rev_row["m"]) + 1
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO process_specs (spec_version, revision, is_active, rules_json, updated_at)
                    VALUES (?, ?, 0, ?, ?)
                    """,
                    (spec_version, next_rev, json.dumps(rules_payload, ensure_ascii=False, sort_keys=True), now),
                )
                self._conn.execute("COMMIT")
                self._spec_cache.clear()
                self._active_spec_cache = None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        if activate:
            if expected_lock_revision is None:
                expected_lock_revision = self.get_active_spec().lock_revision
            return self.switch_active_spec(spec_version, expected_lock_revision)
        return self.get_spec(spec_version)

    def switch_active_spec(self, target_version: str, expected_lock_revision: int) -> ProcessSpecProfile:
        """Atomically switch or roll back active welding spec with optimistic locking."""
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                target = self._conn.execute(
                    "SELECT spec_version FROM process_specs WHERE spec_version = ?",
                    (target_version,),
                ).fetchone()
                if target is None:
                    raise SpecNotFoundError(f"Cannot switch to unknown spec: {target_version}")
                cur = self._conn.execute(
                    """
                    UPDATE spec_meta
                    SET active_spec_version = ?, lock_revision = lock_revision + 1, updated_at = ?
                    WHERE singleton = 1 AND lock_revision = ?
                    """,
                    (target_version, now, expected_lock_revision),
                )
                if cur.rowcount != 1:
                    actual = self._conn.execute(
                        "SELECT lock_revision FROM spec_meta WHERE singleton = 1"
                    ).fetchone()
                    actual_rev = int(actual["lock_revision"]) if actual else -1
                    raise OptimisticLockError(
                        f"Spec lock conflict: expected revision {expected_lock_revision}, actual {actual_rev}"
                    )
                new_lock_revision = expected_lock_revision + 1
                self._conn.execute("UPDATE process_specs SET is_active = 0")
                self._conn.execute(
                    "UPDATE process_specs SET is_active = 1, updated_at = ? WHERE spec_version = ?",
                    (now, target_version),
                )
                # Every switch bumps the lock epoch, so any session not bound to the
                # fresh (spec_version, lock_revision) pair is stale — including sessions
                # bound to the same spec *name* under an older lock revision.
                self._conn.execute(
                    """
                    UPDATE vin_sessions
                    SET status = ?, session_revision = session_revision + 1, updated_at = ?
                    WHERE status = ?
                      AND (bound_spec_version != ? OR bound_lock_revision != ?)
                    """,
                    (
                        SessionState.STALE_ISOLATED.value,
                        now,
                        SessionState.ACTIVE.value,
                        target_version,
                        new_lock_revision,
                    ),
                )
                self._conn.execute("COMMIT")
                self._spec_cache.clear()
                self._active_spec_cache = None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return self.get_active_spec()

    def bind_or_get_session(self, vin: str, station_id: str) -> StationSessionRecord:
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                meta = self._conn.execute(
                    "SELECT active_spec_version, lock_revision FROM spec_meta WHERE singleton = 1"
                ).fetchone()
                active_ver = str(meta["active_spec_version"])
                lock_rev = int(meta["lock_revision"])
                existing = self._conn.execute("SELECT * FROM vin_sessions WHERE vin = ?", (vin,)).fetchone()
                if existing is None:
                    self._conn.execute(
                        """
                        INSERT INTO vin_sessions (
                            vin, station_id, bound_spec_version, bound_lock_revision,
                            bytes_consumed, chars_consumed, tickets_committed, tickets_quarantined,
                            session_revision, status, updated_at
                        ) VALUES (?, ?, ?, ?, 0, 0, 0, 0, 1, ?, ?)
                        """,
                        (vin, station_id, active_ver, lock_rev, SessionState.ACTIVE.value, now),
                    )
                elif existing["status"] == SessionState.STALE_ISOLATED.value or (
                    str(existing["bound_spec_version"]) != active_ver
                    or int(existing["bound_lock_revision"]) != lock_rev
                ):
                    # Rebind stale-isolated sessions and any ACTIVE session whose
                    # (spec, lock) binding no longer matches the current epoch.
                    self._conn.execute(
                        """
                        UPDATE vin_sessions
                        SET station_id = ?, bound_spec_version = ?, bound_lock_revision = ?,
                            session_revision = session_revision + 1, status = ?, updated_at = ?
                        WHERE vin = ?
                        """,
                        (station_id, active_ver, lock_rev, SessionState.ACTIVE.value, now, vin),
                    )
                row = self._conn.execute("SELECT * FROM vin_sessions WHERE vin = ?", (vin,)).fetchone()
                self._conn.execute("COMMIT")
                return self._row_to_session(row)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def update_session_progress(
        self,
        vin: str,
        bytes_delta: int,
        chars_delta: int,
        expected_session_revision: int,
    ) -> StationSessionRecord:
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    UPDATE vin_sessions
                    SET bytes_consumed = bytes_consumed + ?,
                        chars_consumed = chars_consumed + ?,
                        session_revision = session_revision + 1,
                        updated_at = ?
                    WHERE vin = ? AND session_revision = ?
                    """,
                    (bytes_delta, chars_delta, now, vin, expected_session_revision),
                )
                if cur.rowcount != 1:
                    raise OptimisticLockError(
                        f"Session revision conflict for VIN {vin}: expected {expected_session_revision}"
                    )
                row = self._conn.execute("SELECT * FROM vin_sessions WHERE vin = ?", (vin,)).fetchone()
                self._conn.execute("COMMIT")
                return self._row_to_session(row)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def commit_release_decision(
        self,
        *,
        idempotency_key: str,
        vin: str,
        station_id: str,
        ticket_id: str,
        expected_spec_version: str,
        expected_lock_revision: int,
        decision: str,
        severity: str,
        defect_codes: tuple[str, ...],
        conflicts: tuple[str, ...],
        payload_sha256: str,
        bytes_delta: int = 0,
        chars_delta: int = 0,
    ) -> ReleaseOrderRecord:
        """Atomically commit a release decision with idempotency and spec-version guard."""
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM release_ledger WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    if str(existing["payload_sha256"]) != payload_sha256:
                        raise IdempotencyConflictError(
                            f"Idempotency key {idempotency_key} reused with mismatched payload digest"
                        )
                    self._conn.execute("COMMIT")
                    return self._row_to_release(existing, deduplicated=True)

                meta = self._conn.execute(
                    "SELECT active_spec_version, lock_revision FROM spec_meta WHERE singleton = 1"
                ).fetchone()
                if (
                    str(meta["active_spec_version"]) != expected_spec_version
                    or int(meta["lock_revision"]) != expected_lock_revision
                ):
                    raise StaleSpecCommitError(
                        f"Stale spec commit blocked: frame bound to {expected_spec_version}@{expected_lock_revision}, "
                        f"active is {meta['active_spec_version']}@{meta['lock_revision']}"
                    )

                release_hash = hashlib.sha256(f"{idempotency_key}:{vin}:{ticket_id}".encode("utf-8")).hexdigest()[:12]
                release_id = f"REL-{release_hash.upper()}"
                self._conn.execute(
                    """
                    INSERT INTO release_ledger (
                        idempotency_key, release_id, vin, station_id, ticket_id,
                        spec_version, spec_revision, decision, severity,
                        defect_codes_json, conflicts_json, payload_sha256, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        idempotency_key,
                        release_id,
                        vin,
                        station_id,
                        ticket_id,
                        expected_spec_version,
                        expected_lock_revision,
                        decision,
                        severity,
                        json.dumps(list(defect_codes), ensure_ascii=False),
                        json.dumps(list(conflicts), ensure_ascii=False),
                        payload_sha256,
                        now,
                    ),
                )
                self._conn.execute(
                    """
                    UPDATE vin_sessions
                    SET tickets_committed = tickets_committed + 1,
                        bytes_consumed = bytes_consumed + ?,
                        chars_consumed = chars_consumed + ?,
                        session_revision = session_revision + 1,
                        updated_at = ?
                    WHERE vin = ?
                    """,
                    (bytes_delta, chars_delta, now, vin),
                )
                row = self._conn.execute(
                    "SELECT * FROM release_ledger WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                self._conn.execute("COMMIT")
                return self._row_to_release(row, deduplicated=False)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def record_quarantine(
        self,
        *,
        quarantine_id: str,
        vin: str,
        station_id: str,
        spec_version: str,
        reason_code: str,
        detail: str,
        start_char: int,
        end_char: int,
        payload_sha256: str,
        raw_excerpt: str,
        recovered: bool,
    ) -> PersistedQuarantineRow:
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO quarantine_records (
                        quarantine_id, vin, station_id, spec_version, reason_code, detail,
                        start_char, end_char, payload_sha256, raw_excerpt, recovered, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        quarantine_id,
                        vin,
                        station_id,
                        spec_version,
                        reason_code,
                        detail,
                        start_char,
                        end_char,
                        payload_sha256,
                        raw_excerpt[:512],
                        1 if recovered else 0,
                        now,
                    ),
                )
                if cur.rowcount == 1:
                    # Only a genuinely new isolation record may bump the per-session
                    # counter; replayed duplicate bad frames must not inflate it.
                    self._conn.execute(
                        """
                        UPDATE vin_sessions
                        SET tickets_quarantined = tickets_quarantined + 1,
                            session_revision = session_revision + 1,
                            updated_at = ?
                        WHERE vin = ?
                        """,
                        (now, vin),
                    )
                row = self._conn.execute(
                    "SELECT * FROM quarantine_records WHERE quarantine_id = ?",
                    (quarantine_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
                return self._row_to_quarantine(row)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_sessions(self, vin: str | None = None) -> list[StationSessionRecord]:
        with self._lock:
            if vin:
                rows = self._conn.execute("SELECT * FROM vin_sessions WHERE vin = ?", (vin,)).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM vin_sessions ORDER BY vin ASC").fetchall()
            return [self._row_to_session(r) for r in rows]

    def list_releases(self, vin: str | None = None, spec_version: str | None = None) -> list[ReleaseOrderRecord]:
        with self._lock:
            clauses: list[str] = []
            params: list[Any] = []
            if vin:
                clauses.append("vin = ?")
                params.append(vin)
            if spec_version:
                clauses.append("spec_version = ?")
                params.append(spec_version)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = self._conn.execute(
                f"SELECT * FROM release_ledger {where} ORDER BY rowid ASC",
                tuple(params),
            ).fetchall()
            return [self._row_to_release(r, deduplicated=False) for r in rows]

    def find_release_by_ticket(self, vin: str, ticket_id: str) -> ReleaseOrderRecord | None:
        """Return the latest atomically committed release for a VIN ticket, if any."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM release_ledger
                WHERE vin = ? AND ticket_id = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (vin, ticket_id),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_release(row, deduplicated=False)

    def list_quarantine(self, vin: str | None = None) -> list[PersistedQuarantineRow]:
        with self._lock:
            if vin:
                rows = self._conn.execute(
                    "SELECT * FROM quarantine_records WHERE vin = ? ORDER BY rowid ASC",
                    (vin,),
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM quarantine_records ORDER BY rowid ASC").fetchall()
            return [self._row_to_quarantine(r) for r in rows]

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> StationSessionRecord:
        return StationSessionRecord(
            vin=str(row["vin"]),
            station_id=str(row["station_id"]),
            bound_spec_version=str(row["bound_spec_version"]),
            bound_lock_revision=int(row["bound_lock_revision"]),
            bytes_consumed=int(row["bytes_consumed"]),
            chars_consumed=int(row["chars_consumed"]),
            tickets_committed=int(row["tickets_committed"]),
            tickets_quarantined=int(row["tickets_quarantined"]),
            session_revision=int(row["session_revision"]),
            status=SessionState(str(row["status"])),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_release(row: sqlite3.Row, deduplicated: bool) -> ReleaseOrderRecord:
        return ReleaseOrderRecord(
            release_id=str(row["release_id"]),
            idempotency_key=str(row["idempotency_key"]),
            vin=str(row["vin"]),
            station_id=str(row["station_id"]),
            ticket_id=str(row["ticket_id"]),
            spec_version=str(row["spec_version"]),
            spec_revision=int(row["spec_revision"]),
            decision=str(row["decision"]),
            severity=str(row["severity"]),
            defect_codes=tuple(json.loads(row["defect_codes_json"])),
            conflicts=tuple(json.loads(row["conflicts_json"])),
            payload_sha256=str(row["payload_sha256"]),
            deduplicated=deduplicated,
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_quarantine(row: sqlite3.Row) -> PersistedQuarantineRow:
        return PersistedQuarantineRow(
            quarantine_id=str(row["quarantine_id"]),
            vin=str(row["vin"]),
            station_id=str(row["station_id"]),
            spec_version=str(row["spec_version"]),
            reason_code=str(row["reason_code"]),
            detail=str(row["detail"]),
            start_char=int(row["start_char"]),
            end_char=int(row["end_char"]),
            payload_sha256=str(row["payload_sha256"]),
            raw_excerpt=str(row["raw_excerpt"]),
            recovered=bool(row["recovered"]),
            created_at=str(row["created_at"]),
        )
