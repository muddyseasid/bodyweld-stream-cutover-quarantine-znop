"""Contracts for spot-weld defect code, metrology tolerance, and spec validation."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class DefectSeverity(str, Enum):
    """Ordered severity ranks for body-in-white welding defects."""

    COSMETIC = "COSMETIC"
    MINOR = "MINOR"
    MAJOR = "MAJOR"
    CRITICAL = "CRITICAL"

    @property
    def rank(self) -> int:
        return {
            "COSMETIC": 1,
            "MINOR": 2,
            "MAJOR": 3,
            "CRITICAL": 4,
        }[self.value]


class ViolationCode(str, Enum):
    """Typed validation failure codes returned by defect_code_validator."""

    UNKNOWN_DEFECT_CODE = "UNKNOWN_DEFECT_CODE"
    DEPRECATED_DEFECT_CODE = "DEPRECATED_DEFECT_CODE"
    UNKNOWN_BODY_ZONE = "UNKNOWN_BODY_ZONE"
    SPEC_VERSION_MISMATCH = "SPEC_VERSION_MISMATCH"
    NUGGET_UNDERSIZED = "NUGGET_UNDERSIZED"
    SHEET_GAP_EXCEEDED = "SHEET_GAP_EXCEEDED"
    INDENTATION_EXCEEDED = "INDENTATION_EXCEEDED"
    CLAMP_FORCE_OUT_OF_RANGE = "CLAMP_FORCE_OUT_OF_RANGE"
    INVALID_NUMERIC_FIELD = "INVALID_NUMERIC_FIELD"
    COSMETIC_COUNT_EXCEEDED = "COSMETIC_COUNT_EXCEEDED"


@dataclass(frozen=True)
class DefectMeasurement:
    """Normalized spot-weld defect item extracted from a ticket payload."""

    spot_id: str
    zone: str
    defect_code: str
    nugget_mm: float | None = None
    sheet_gap_mm: float | None = None
    indentation_pct: float | None = None
    force_n: float | None = None
    defect_count: int = 1
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "spot_id": self.spot_id,
            "zone": self.zone,
            "defect_code": self.defect_code,
            "nugget_mm": self.nugget_mm,
            "sheet_gap_mm": self.sheet_gap_mm,
            "indentation_pct": self.indentation_pct,
            "force_n": self.force_n,
            "defect_count": self.defect_count,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class ValidationIssue:
    """Single validation violation or tolerance breach on a weld spot."""

    code: ViolationCode
    spot_id: str
    field_name: str
    message: str
    escalated_severity: DefectSeverity | None = None
    escalated_action: str | None = None
    quarantine_required: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "spot_id": self.spot_id,
            "field_name": self.field_name,
            "message": self.message,
            "escalated_severity": self.escalated_severity.value if self.escalated_severity else None,
            "escalated_action": self.escalated_action,
            "quarantine_required": self.quarantine_required,
        }


@dataclass(frozen=True)
class DefectValidationReport:
    """Aggregated validation outcome for all defect items in a welding ticket."""

    ticket_id: str
    spec_version: str
    valid_schema: bool
    quarantine_required: bool
    highest_severity: DefectSeverity
    required_min_action: str
    validated_items: tuple[DefectMeasurement, ...] = field(default_factory=tuple)
    issues: tuple[ValidationIssue, ...] = field(default_factory=tuple)
    normalized_codes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "spec_version": self.spec_version,
            "valid_schema": self.valid_schema,
            "quarantine_required": self.quarantine_required,
            "highest_severity": self.highest_severity.value,
            "required_min_action": self.required_min_action,
            "validated_items": [item.to_dict() for item in self.validated_items],
            "issues": [issue.to_dict() for issue in self.issues],
            "normalized_codes": list(self.normalized_codes),
        }
