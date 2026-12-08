"""Contracts for malformed ticket quarantine and byte-stream resynchronization."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class QuarantineReason(str, Enum):
    """Canonical quarantine categories for damaged or policy-rejected frames."""

    UNCLOSED_FENCE = "UNCLOSED_FENCE"
    MALFORMED_JSON = "MALFORMED_JSON"
    MALFORMED_KV = "MALFORMED_KV"
    UNCLOSED_QUOTE = "UNCLOSED_QUOTE"
    INVALID_ESCAPE_SEQUENCE = "INVALID_ESCAPE_SEQUENCE"
    NESTING_DEPTH_EXCEEDED = "NESTING_DEPTH_EXCEEDED"
    PAYLOAD_OVERFLOW = "PAYLOAD_OVERFLOW"
    LINE_LENGTH_OVERFLOW = "LINE_LENGTH_OVERFLOW"
    ILLEGAL_STRAY_CLOSE = "ILLEGAL_STRAY_CLOSE"
    ORPHAN_REWORK_ACTION = "ORPHAN_REWORK_ACTION"
    UNKNOWN_FENCE_TAG = "UNKNOWN_FENCE_TAG"
    UNKNOWN_DEFECT_CODE = "UNKNOWN_DEFECT_CODE"
    DEPRECATED_DEFECT_CODE = "DEPRECATED_DEFECT_CODE"
    UNKNOWN_BODY_ZONE = "UNKNOWN_BODY_ZONE"
    SPEC_VERSION_MISMATCH = "SPEC_VERSION_MISMATCH"
    STALE_SPEC_PARTIAL_FRAME = "STALE_SPEC_PARTIAL_FRAME"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    VALIDATION_REJECTED = "VALIDATION_REJECTED"


@dataclass(frozen=True)
class QuarantineEntry:
    """Isolated broken ticket record with deterministic fingerprint and span offsets."""

    quarantine_id: str
    vin: str
    station_id: str
    spec_version: str
    reason: QuarantineReason
    detail: str
    start_char: int
    end_char: int
    payload_sha256: str
    raw_excerpt: str
    recovered: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "quarantine_id": self.quarantine_id,
            "vin": self.vin,
            "station_id": self.station_id,
            "spec_version": self.spec_version,
            "reason": self.reason.value,
            "detail": self.detail,
            "start_char": self.start_char,
            "end_char": self.end_char,
            "payload_sha256": self.payload_sha256,
            "raw_excerpt": self.raw_excerpt,
            "recovered": self.recovered,
        }


@dataclass(frozen=True)
class ResyncScanResult:
    """Result of locating the next valid welding ticket boundary in a damaged byte stream."""

    found: bool
    resume_byte_offset: int
    marker_kind: str
    skipped_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "resume_byte_offset": self.resume_byte_offset,
            "marker_kind": self.marker_kind,
            "skipped_bytes": self.skipped_bytes,
        }


@dataclass(frozen=True)
class QuarantineSummary:
    """Aggregated telemetry over quarantined tickets across active VIN streams."""

    total_entries: int
    recovered_count: int
    unrecovered_count: int
    by_reason: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_entries": self.total_entries,
            "recovered_count": self.recovered_count,
            "unrecovered_count": self.unrecovered_count,
            "by_reason": dict(self.by_reason),
        }
