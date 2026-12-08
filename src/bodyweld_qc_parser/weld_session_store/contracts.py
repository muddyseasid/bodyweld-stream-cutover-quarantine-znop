"""Persistent session, process specification, and release ledger contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class SessionState(str, Enum):
    """Lifecycle states of a VIN station streaming session."""

    ACTIVE = "ACTIVE"
    STALE_ISOLATED = "STALE_ISOLATED"
    CLOSED = "CLOSED"


class StoreError(Exception):
    """Base error for weld session store operations."""


class OptimisticLockError(StoreError):
    """Raised when an expected revision no longer matches persisted state."""


class StaleSpecCommitError(StoreError):
    """Raised when a commit targets a superseded welding process specification."""


class IdempotencyConflictError(StoreError):
    """Raised when an idempotency key is reused with a different payload digest."""


class SpecNotFoundError(StoreError):
    """Raised when a requested process specification version does not exist."""


@dataclass(frozen=True)
class DefectRuleSpec:
    """Versioned defect rule definition stored in a welding process profile."""

    code: str
    label: str
    severity: str
    min_action: str
    deprecated: bool = False
    max_cosmetic_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "severity": self.severity,
            "min_action": self.min_action,
            "deprecated": self.deprecated,
            "max_cosmetic_count": self.max_cosmetic_count,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DefectRuleSpec":
        return cls(
            code=str(data["code"]),
            label=str(data["label"]),
            severity=str(data["severity"]),
            min_action=str(data["min_action"]),
            deprecated=bool(data.get("deprecated", False)),
            max_cosmetic_count=int(data.get("max_cosmetic_count", 0)),
        )


@dataclass(frozen=True)
class ProcessSpecProfile:
    """Complete welding process specification bound to active VIN streams."""

    spec_version: str
    revision: int
    is_active: bool
    lock_revision: int
    allowed_zones: tuple[str, ...]
    min_nugget_mm_by_zone: dict[str, float]
    max_sheet_gap_mm: float
    max_indentation_pct: float
    min_force_n: float
    max_force_n: float
    defect_rules: dict[str, DefectRuleSpec]
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "spec_version": self.spec_version,
            "revision": self.revision,
            "is_active": self.is_active,
            "lock_revision": self.lock_revision,
            "allowed_zones": list(self.allowed_zones),
            "min_nugget_mm_by_zone": dict(self.min_nugget_mm_by_zone),
            "max_sheet_gap_mm": self.max_sheet_gap_mm,
            "max_indentation_pct": self.max_indentation_pct,
            "min_force_n": self.min_force_n,
            "max_force_n": self.max_force_n,
            "defect_rules": {k: v.to_dict() for k, v in self.defect_rules.items()},
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class StationSessionRecord:
    """Persisted checkpoint of an inspection stream for a single body VIN."""

    vin: str
    station_id: str
    bound_spec_version: str
    bound_lock_revision: int
    bytes_consumed: int
    chars_consumed: int
    tickets_committed: int
    tickets_quarantined: int
    session_revision: int
    status: SessionState
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "vin": self.vin,
            "station_id": self.station_id,
            "bound_spec_version": self.bound_spec_version,
            "bound_lock_revision": self.bound_lock_revision,
            "bytes_consumed": self.bytes_consumed,
            "chars_consumed": self.chars_consumed,
            "tickets_committed": self.tickets_committed,
            "tickets_quarantined": self.tickets_quarantined,
            "session_revision": self.session_revision,
            "status": self.status.value,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class ReleaseOrderRecord:
    """Atomically persisted assembly release or line-stop decision."""

    release_id: str
    idempotency_key: str
    vin: str
    station_id: str
    ticket_id: str
    spec_version: str
    spec_revision: int
    decision: str
    severity: str
    defect_codes: tuple[str, ...]
    conflicts: tuple[str, ...] = field(default_factory=tuple)
    payload_sha256: str = ""
    deduplicated: bool = False
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "release_id": self.release_id,
            "idempotency_key": self.idempotency_key,
            "vin": self.vin,
            "station_id": self.station_id,
            "ticket_id": self.ticket_id,
            "spec_version": self.spec_version,
            "spec_revision": self.spec_revision,
            "decision": self.decision,
            "severity": self.severity,
            "defect_codes": list(self.defect_codes),
            "conflicts": list(self.conflicts),
            "payload_sha256": self.payload_sha256,
            "deduplicated": self.deduplicated,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class PersistedQuarantineRow:
    """Persisted record of an isolated malformed or stale welding ticket."""

    quarantine_id: str
    vin: str
    station_id: str
    spec_version: str
    reason_code: str
    detail: str
    start_char: int
    end_char: int
    payload_sha256: str
    raw_excerpt: str
    recovered: bool
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "quarantine_id": self.quarantine_id,
            "vin": self.vin,
            "station_id": self.station_id,
            "spec_version": self.spec_version,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "start_char": self.start_char,
            "end_char": self.end_char,
            "payload_sha256": self.payload_sha256,
            "raw_excerpt": self.raw_excerpt,
            "recovered": self.recovered,
            "created_at": self.created_at,
        }
