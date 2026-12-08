"""Spot-weld defect code dictionary, unit/tolerance validation, and spec compliance engine."""

from __future__ import annotations

import math
import re
from typing import Any

from bodyweld_qc_parser.weld_session_store.contracts import ProcessSpecProfile

from .contracts import (
    DefectMeasurement,
    DefectSeverity,
    DefectValidationReport,
    ValidationIssue,
    ViolationCode,
)

ACTION_RANK: dict[str, int] = {
    "RELEASE_GATE": 0,
    "ADVISORY_LOG": 1,
    "REWORK_POLISH": 2,
    "REWORK_SPOT_ADD": 3,
    "REWORK_TIG": 4,
    "HOLD_LINE": 5,
    "SCRAP_SHELL": 6,
}

_NUMBER_WITH_UNIT_RE = re.compile(
    r"^\s*([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(mm|kn|n|%)?\s*$",
    re.IGNORECASE,
)


def parse_metrology_number(raw: Any, expected_unit: str = "") -> float | None:
    """Parse numeric metrology values supporting thousand separators and units (mm/N/kN/%)."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValueError(f"Boolean is not a valid metrology value: {raw!r}")
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val):
            raise ValueError(f"Non-finite metrology number: {raw!r}")
        return val
    text = str(raw).strip()
    match = _NUMBER_WITH_UNIT_RE.match(text)
    if not match:
        raise ValueError(f"Unparseable metrology measurement: {raw!r}")
    numeric_str = match.group(1).replace(",", "")
    unit = (match.group(2) or "").lower()
    val = float(numeric_str)
    if not math.isfinite(val):
        raise ValueError(f"Non-finite metrology number: {raw!r}")
    if expected_unit == "n" and unit == "kn":
        val *= 1000.0
    elif unit and expected_unit and unit != expected_unit.lower():
        raise ValueError(f"Unit mismatch: got {unit!r}, expected {expected_unit!r}")
    return val


def _pick_stricter_action(current: str, candidate: str) -> str:
    return candidate if ACTION_RANK.get(candidate, 0) > ACTION_RANK.get(current, 0) else current


def _pick_higher_severity(current: DefectSeverity, candidate: DefectSeverity) -> DefectSeverity:
    return candidate if candidate.rank > current.rank else current


class DefectCodeValidator:
    """Validates parsed weld defect items against a versioned ProcessSpecProfile."""

    def validate_ticket(
        self,
        ticket_id: str,
        raw_items: list[dict[str, Any]],
        spec: ProcessSpecProfile,
        declared_spec_version: str | None = None,
    ) -> DefectValidationReport:
        issues: list[ValidationIssue] = []
        validated: list[DefectMeasurement] = []
        codes: list[str] = []
        highest_severity = DefectSeverity.COSMETIC
        required_action = "RELEASE_GATE"
        quarantine_required = False

        if declared_spec_version and declared_spec_version != spec.spec_version:
            quarantine_required = True
            issues.append(
                ValidationIssue(
                    code=ViolationCode.SPEC_VERSION_MISMATCH,
                    spot_id="*",
                    field_name="spec_version",
                    message=(
                        f"Ticket declared spec {declared_spec_version} does not match "
                        f"active session spec {spec.spec_version}"
                    ),
                    quarantine_required=True,
                )
            )

        if not raw_items:
            return DefectValidationReport(
                ticket_id=ticket_id,
                spec_version=spec.spec_version,
                valid_schema=not quarantine_required,
                quarantine_required=quarantine_required,
                highest_severity=highest_severity,
                required_min_action=required_action,
                validated_items=(),
                issues=tuple(issues),
                normalized_codes=(),
            )

        for idx, raw in enumerate(raw_items):
            spot_id = str(raw.get("spot_id") or f"SPOT-{idx + 1}").strip()
            zone = str(raw.get("zone") or "").strip().upper()
            code = str(raw.get("defect_code") or "").strip().upper()
            notes = str(raw.get("notes") or "").strip()

            if zone not in spec.allowed_zones:
                quarantine_required = True
                issues.append(
                    ValidationIssue(
                        code=ViolationCode.UNKNOWN_BODY_ZONE,
                        spot_id=spot_id,
                        field_name="zone",
                        message=f"Body zone {zone!r} is not in allowlist for {spec.spec_version}",
                        quarantine_required=True,
                    )
                )

            rule = spec.defect_rules.get(code)
            if rule is None:
                quarantine_required = True
                issues.append(
                    ValidationIssue(
                        code=ViolationCode.UNKNOWN_DEFECT_CODE,
                        spot_id=spot_id,
                        field_name="defect_code",
                        message=f"Defect code {code!r} is undefined in {spec.spec_version}",
                        quarantine_required=True,
                    )
                )
                continue

            if rule.deprecated:
                quarantine_required = True
                issues.append(
                    ValidationIssue(
                        code=ViolationCode.DEPRECATED_DEFECT_CODE,
                        spot_id=spot_id,
                        field_name="defect_code",
                        message=f"Defect code {code} is deprecated under {spec.spec_version}",
                        quarantine_required=True,
                    )
                )
                continue

            try:
                nugget_mm = parse_metrology_number(raw.get("nugget_mm"), expected_unit="mm")
                sheet_gap_mm = parse_metrology_number(raw.get("sheet_gap_mm"), expected_unit="mm")
                indentation_pct = parse_metrology_number(raw.get("indentation_pct"), expected_unit="%")
                force_n = parse_metrology_number(raw.get("force_n"), expected_unit="n")
                count_raw = raw.get("defect_count", 1)
                defect_count = int(str(count_raw).replace(",", ""))
                if defect_count < 1:
                    raise ValueError("defect_count must be >= 1")
            except (ValueError, TypeError) as exc:
                quarantine_required = True
                issues.append(
                    ValidationIssue(
                        code=ViolationCode.INVALID_NUMERIC_FIELD,
                        spot_id=spot_id,
                        field_name="measurements",
                        message=str(exc),
                        quarantine_required=True,
                    )
                )
                continue

            rule_sev = DefectSeverity(rule.severity)
            highest_severity = _pick_higher_severity(highest_severity, rule_sev)
            required_action = _pick_stricter_action(required_action, rule.min_action)

            if rule_sev == DefectSeverity.COSMETIC and rule.max_cosmetic_count > 0 and defect_count > rule.max_cosmetic_count:
                highest_severity = _pick_higher_severity(highest_severity, DefectSeverity.MINOR)
                required_action = _pick_stricter_action(required_action, "REWORK_POLISH")
                issues.append(
                    ValidationIssue(
                        code=ViolationCode.COSMETIC_COUNT_EXCEEDED,
                        spot_id=spot_id,
                        field_name="defect_count",
                        message=(
                            f"Cosmetic defect count {defect_count} exceeds cap {rule.max_cosmetic_count} "
                            f"for {code}; escalated to REWORK_POLISH"
                        ),
                        escalated_severity=DefectSeverity.MINOR,
                        escalated_action="REWORK_POLISH",
                    )
                )

            if nugget_mm is not None and zone in spec.min_nugget_mm_by_zone:
                min_nugget = spec.min_nugget_mm_by_zone[zone]
                if nugget_mm < min_nugget:
                    severe_drop = nugget_mm < min_nugget * 0.85
                    esc_sev = DefectSeverity.CRITICAL if severe_drop else DefectSeverity.MAJOR
                    esc_act = "HOLD_LINE" if severe_drop else "REWORK_SPOT_ADD"
                    highest_severity = _pick_higher_severity(highest_severity, esc_sev)
                    required_action = _pick_stricter_action(required_action, esc_act)
                    issues.append(
                        ValidationIssue(
                            code=ViolationCode.NUGGET_UNDERSIZED,
                            spot_id=spot_id,
                            field_name="nugget_mm",
                            message=(
                                f"Nugget diameter {nugget_mm:.2f}mm below {zone} minimum "
                                f"{min_nugget:.2f}mm ({spec.spec_version})"
                            ),
                            escalated_severity=esc_sev,
                            escalated_action=esc_act,
                        )
                    )

            if sheet_gap_mm is not None and sheet_gap_mm > spec.max_sheet_gap_mm:
                highest_severity = _pick_higher_severity(highest_severity, DefectSeverity.MAJOR)
                required_action = _pick_stricter_action(required_action, "REWORK_TIG")
                issues.append(
                    ValidationIssue(
                        code=ViolationCode.SHEET_GAP_EXCEEDED,
                        spot_id=spot_id,
                        field_name="sheet_gap_mm",
                        message=f"Sheet gap {sheet_gap_mm:.2f}mm exceeds {spec.max_sheet_gap_mm:.2f}mm",
                        escalated_severity=DefectSeverity.MAJOR,
                        escalated_action="REWORK_TIG",
                    )
                )

            if indentation_pct is not None and indentation_pct > spec.max_indentation_pct:
                highest_severity = _pick_higher_severity(highest_severity, DefectSeverity.MAJOR)
                required_action = _pick_stricter_action(required_action, "REWORK_TIG")
                issues.append(
                    ValidationIssue(
                        code=ViolationCode.INDENTATION_EXCEEDED,
                        spot_id=spot_id,
                        field_name="indentation_pct",
                        message=f"Indentation {indentation_pct:.1f}% exceeds {spec.max_indentation_pct:.1f}%",
                        escalated_severity=DefectSeverity.MAJOR,
                        escalated_action="REWORK_TIG",
                    )
                )

            if force_n is not None and (force_n < spec.min_force_n or force_n > spec.max_force_n):
                highest_severity = _pick_higher_severity(highest_severity, DefectSeverity.CRITICAL)
                required_action = _pick_stricter_action(required_action, "HOLD_LINE")
                issues.append(
                    ValidationIssue(
                        code=ViolationCode.CLAMP_FORCE_OUT_OF_RANGE,
                        spot_id=spot_id,
                        field_name="force_n",
                        message=(
                            f"Electrode force {force_n:.1f}N outside "
                            f"[{spec.min_force_n:.0f}N, {spec.max_force_n:.0f}N]"
                        ),
                        escalated_severity=DefectSeverity.CRITICAL,
                        escalated_action="HOLD_LINE",
                    )
                )

            codes.append(code)
            validated.append(
                DefectMeasurement(
                    spot_id=spot_id,
                    zone=zone,
                    defect_code=code,
                    nugget_mm=nugget_mm,
                    sheet_gap_mm=sheet_gap_mm,
                    indentation_pct=indentation_pct,
                    force_n=force_n,
                    defect_count=defect_count,
                    notes=notes,
                )
            )

        return DefectValidationReport(
            ticket_id=ticket_id,
            spec_version=spec.spec_version,
            valid_schema=not quarantine_required,
            quarantine_required=quarantine_required,
            highest_severity=highest_severity,
            required_min_action=required_action,
            validated_items=tuple(validated),
            issues=tuple(issues),
            normalized_codes=tuple(codes),
        )
