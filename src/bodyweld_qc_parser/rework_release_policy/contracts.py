"""Contracts for incremental early-emit vs full-frame rework release arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class EmitDisposition(str, Enum):
    """Disposition selected by the rework release arbitration policy."""

    EARLY_ADVISORY = "EARLY_ADVISORY"
    HELD_FOR_FULL_BLOCK = "HELD_FOR_FULL_BLOCK"
    COMMITTED_RELEASE = "COMMITTED_RELEASE"
    DEDUPLICATED_RELEASE = "DEDUPLICATED_RELEASE"
    QUARANTINED = "QUARANTINED"


@dataclass(frozen=True)
class EarlyAdvisoryEvent:
    """Safe informational summary event emitted incrementally before block completion."""

    vin: str
    station_id: str
    spec_version: str
    seq_no: int
    disposition: EmitDisposition
    summary_text: str
    referenced_codes: tuple[str, ...]
    start_char: int
    end_char: int
    hold_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "vin": self.vin,
            "station_id": self.station_id,
            "spec_version": self.spec_version,
            "seq_no": self.seq_no,
            "disposition": self.disposition.value,
            "summary_text": self.summary_text,
            "referenced_codes": list(self.referenced_codes),
            "start_char": self.start_char,
            "end_char": self.end_char,
            "hold_reason": self.hold_reason,
        }


@dataclass(frozen=True)
class ConflictTrace:
    """Explicit audit record when multiple defect rules or actions conflict."""

    rule_kind: str
    requested_action: str | None
    enforced_action: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_kind": self.rule_kind,
            "requested_action": self.requested_action,
            "enforced_action": self.enforced_action,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class PolicyDecisionResult:
    """Full-frame validation, conflict arbitration, and atomic persistence outcome."""

    disposition: EmitDisposition
    vin: str
    station_id: str
    ticket_id: str
    spec_version: str
    spec_lock_revision: int
    decision: str
    severity: str
    release_id: str | None = None
    idempotency_key: str = ""
    deduplicated: bool = False
    defect_codes: tuple[str, ...] = field(default_factory=tuple)
    conflicts: tuple[ConflictTrace, ...] = field(default_factory=tuple)
    quarantine_reason: str = ""
    quarantine_detail: str = ""
    payload_sha256: str = ""
    start_char: int = 0
    end_char: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "disposition": self.disposition.value,
            "vin": self.vin,
            "station_id": self.station_id,
            "ticket_id": self.ticket_id,
            "spec_version": self.spec_version,
            "spec_lock_revision": self.spec_lock_revision,
            "decision": self.decision,
            "severity": self.severity,
            "release_id": self.release_id,
            "idempotency_key": self.idempotency_key,
            "deduplicated": self.deduplicated,
            "defect_codes": list(self.defect_codes),
            "conflicts": [c.to_dict() for c in self.conflicts],
            "quarantine_reason": self.quarantine_reason,
            "quarantine_detail": self.quarantine_detail,
            "payload_sha256": self.payload_sha256,
            "start_char": self.start_char,
            "end_char": self.end_char,
        }
