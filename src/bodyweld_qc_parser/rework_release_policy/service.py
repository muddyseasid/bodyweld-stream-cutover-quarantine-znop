"""Early cosmetic emit vs buffered full-frame structural validation and atomic release commit."""

from __future__ import annotations

from bodyweld_qc_parser.broken_ticket_quarantine.contracts import QuarantineReason
from bodyweld_qc_parser.defect_code_validator.contracts import DefectSeverity, ViolationCode
from bodyweld_qc_parser.defect_code_validator.service import ACTION_RANK, DefectCodeValidator
from bodyweld_qc_parser.ticket_stage_fsm.contracts import StageEvent
from bodyweld_qc_parser.weld_session_store.contracts import (
    IdempotencyConflictError,
    ProcessSpecProfile,
    StaleSpecCommitError,
)
from bodyweld_qc_parser.weld_session_store.service import WeldSessionStore

from .contracts import ConflictTrace, EarlyAdvisoryEvent, EmitDisposition, PolicyDecisionResult

_STRUCTURAL_HOLD_KEYWORDS = (
    "虚焊",
    "冷焊",
    "漏焊",
    "烧穿",
    "裂纹",
    "停线",
    "报废",
    "HOLD_LINE",
    "SCRAP_SHELL",
    "REWORK_TIG",
)


class ReworkReleasePolicy:
    """Arbitrates cosmetic early advisories vs full-frame validated release/stop orders."""

    def __init__(
        self,
        store: WeldSessionStore,
        validator: DefectCodeValidator | None = None,
    ) -> None:
        self._store = store
        self._validator = validator or DefectCodeValidator()

    def evaluate_summary_note(
        self,
        *,
        vin: str,
        station_id: str,
        spec: ProcessSpecProfile,
        event: StageEvent,
    ) -> EarlyAdvisoryEvent:
        """Emit safe cosmetic prose early; withhold notes referencing structural alarm codes."""
        upper_text = event.text.upper()
        matched_structural: list[str] = []

        for keyword in _STRUCTURAL_HOLD_KEYWORDS:
            if keyword.upper() in upper_text:
                matched_structural.append(keyword)

        for code in event.inline_codes:
            norm = code.strip().upper()
            rule = spec.defect_rules.get(norm)
            if rule is not None and rule.severity in (DefectSeverity.MAJOR.value, DefectSeverity.CRITICAL.value):
                matched_structural.append(norm)

        if matched_structural:
            return EarlyAdvisoryEvent(
                vin=vin,
                station_id=station_id,
                spec_version=spec.spec_version,
                seq_no=event.seq_no,
                disposition=EmitDisposition.HELD_FOR_FULL_BLOCK,
                summary_text=event.text,
                referenced_codes=event.inline_codes,
                start_char=event.start_char,
                end_char=event.end_char,
                hold_reason=f"Deferred pending structured validation ({', '.join(matched_structural[:3])})",
            )

        return EarlyAdvisoryEvent(
            vin=vin,
            station_id=station_id,
            spec_version=spec.spec_version,
            seq_no=event.seq_no,
            disposition=EmitDisposition.EARLY_ADVISORY,
            summary_text=event.text,
            referenced_codes=event.inline_codes,
            start_char=event.start_char,
            end_char=event.end_char,
        )

    def arbitrate_and_commit(
        self,
        *,
        vin: str,
        station_id: str,
        bound_spec_version: str,
        bound_lock_revision: int,
        event: StageEvent,
        override_idempotency_key: str | None = None,
        bytes_delta: int = 0,
        chars_delta: int = 0,
    ) -> PolicyDecisionResult:
        """Validate a complete buffered ticket, resolve conflicts, and commit atomically."""
        if event.ticket is None:
            return PolicyDecisionResult(
                disposition=EmitDisposition.QUARANTINED,
                vin=vin,
                station_id=station_id,
                ticket_id="",
                spec_version=bound_spec_version,
                spec_lock_revision=bound_lock_revision,
                decision="QUARANTINED",
                severity=DefectSeverity.CRITICAL.value,
                quarantine_reason=QuarantineReason.VALIDATION_REJECTED.value,
                quarantine_detail="Stage event lacks structured ticket payload",
                payload_sha256=event.payload_sha256,
                start_char=event.start_char,
                end_char=event.end_char,
            )

        ticket = event.ticket
        active_spec = self._store.get_active_spec()
        if (
            bound_spec_version != active_spec.spec_version
            or bound_lock_revision != active_spec.lock_revision
        ):
            return PolicyDecisionResult(
                disposition=EmitDisposition.QUARANTINED,
                vin=vin,
                station_id=station_id,
                ticket_id=ticket.ticket_id,
                spec_version=bound_spec_version,
                spec_lock_revision=bound_lock_revision,
                decision="QUARANTINED",
                severity=DefectSeverity.CRITICAL.value,
                quarantine_reason=QuarantineReason.STALE_SPEC_PARTIAL_FRAME.value,
                quarantine_detail=(
                    f"Frame bound to {bound_spec_version}@{bound_lock_revision} "
                    f"superseded by {active_spec.spec_version}@{active_spec.lock_revision}"
                ),
                payload_sha256=event.payload_sha256,
                start_char=event.start_char,
                end_char=event.end_char,
            )

        report = self._validator.validate_ticket(
            ticket_id=ticket.ticket_id,
            raw_items=[dict(d) for d in ticket.defects],
            spec=active_spec,
            declared_spec_version=ticket.declared_spec_version,
        )

        if report.quarantine_required:
            reason_code = self._map_validation_quarantine_reason(report.issues)
            detail = "; ".join(issue.message for issue in report.issues if issue.quarantine_required)
            return PolicyDecisionResult(
                disposition=EmitDisposition.QUARANTINED,
                vin=vin,
                station_id=station_id,
                ticket_id=ticket.ticket_id,
                spec_version=active_spec.spec_version,
                spec_lock_revision=active_spec.lock_revision,
                decision="QUARANTINED",
                severity=report.highest_severity.value,
                defect_codes=report.normalized_codes,
                quarantine_reason=reason_code.value,
                quarantine_detail=detail or "Schema validation rejected ticket",
                payload_sha256=event.payload_sha256,
                start_char=event.start_char,
                end_char=event.end_char,
            )

        final_action, conflicts = self._resolve_action_conflicts(
            requested_action=ticket.requested_action,
            mandatory_action=report.required_min_action,
            highest_severity=report.highest_severity,
            spec=active_spec,
            codes=report.normalized_codes,
            tolerance_issues=report.issues,
        )

        idem_key = (
            override_idempotency_key
            or ticket.idempotency_key
            or f"{vin}:{ticket.ticket_id}:{active_spec.spec_version}:{event.payload_sha256[:16]}"
        )
        conflict_strings = tuple(f"{c.rule_kind}: {c.detail}" for c in conflicts)

        try:
            record = self._store.commit_release_decision(
                idempotency_key=idem_key,
                vin=vin,
                station_id=station_id,
                ticket_id=ticket.ticket_id,
                expected_spec_version=bound_spec_version,
                expected_lock_revision=bound_lock_revision,
                decision=final_action,
                severity=report.highest_severity.value,
                defect_codes=report.normalized_codes,
                conflicts=conflict_strings,
                payload_sha256=event.payload_sha256,
                bytes_delta=bytes_delta,
                chars_delta=chars_delta,
            )
        except StaleSpecCommitError as exc:
            return PolicyDecisionResult(
                disposition=EmitDisposition.QUARANTINED,
                vin=vin,
                station_id=station_id,
                ticket_id=ticket.ticket_id,
                spec_version=bound_spec_version,
                spec_lock_revision=bound_lock_revision,
                decision="QUARANTINED",
                severity=report.highest_severity.value,
                defect_codes=report.normalized_codes,
                quarantine_reason=QuarantineReason.STALE_SPEC_PARTIAL_FRAME.value,
                quarantine_detail=str(exc),
                payload_sha256=event.payload_sha256,
                start_char=event.start_char,
                end_char=event.end_char,
            )
        except IdempotencyConflictError as exc:
            return PolicyDecisionResult(
                disposition=EmitDisposition.QUARANTINED,
                vin=vin,
                station_id=station_id,
                ticket_id=ticket.ticket_id,
                spec_version=active_spec.spec_version,
                spec_lock_revision=active_spec.lock_revision,
                decision="QUARANTINED",
                severity=report.highest_severity.value,
                defect_codes=report.normalized_codes,
                quarantine_reason=QuarantineReason.IDEMPOTENCY_CONFLICT.value,
                quarantine_detail=str(exc),
                payload_sha256=event.payload_sha256,
                start_char=event.start_char,
                end_char=event.end_char,
            )

        disposition = (
            EmitDisposition.DEDUPLICATED_RELEASE
            if record.deduplicated
            else EmitDisposition.COMMITTED_RELEASE
        )
        return PolicyDecisionResult(
            disposition=disposition,
            vin=record.vin,
            station_id=record.station_id,
            ticket_id=record.ticket_id,
            spec_version=record.spec_version,
            spec_lock_revision=record.spec_revision,
            decision=record.decision,
            severity=record.severity,
            release_id=record.release_id,
            idempotency_key=record.idempotency_key,
            deduplicated=record.deduplicated,
            defect_codes=record.defect_codes,
            conflicts=conflicts,
            payload_sha256=record.payload_sha256,
            start_char=event.start_char,
            end_char=event.end_char,
        )

    @staticmethod
    def _resolve_action_conflicts(
        *,
        requested_action: str | None,
        mandatory_action: str,
        highest_severity: DefectSeverity,
        spec: ProcessSpecProfile,
        codes: tuple[str, ...],
        tolerance_issues: tuple[object, ...],
    ) -> tuple[str, tuple[ConflictTrace, ...]]:
        conflicts: list[ConflictTrace] = []
        distinct_tiers = {
            spec.defect_rules[c].severity for c in codes if c in spec.defect_rules
        }
        if len(distinct_tiers) > 1:
            conflicts.append(
                ConflictTrace(
                    rule_kind="MULTI_SEVERITY_ESCALATION",
                    requested_action=requested_action,
                    enforced_action=mandatory_action,
                    detail=(
                        f"Mixed severity codes ({', '.join(sorted(distinct_tiers))}) "
                        f"resolved to strictest tier {highest_severity.value} -> {mandatory_action}"
                    ),
                )
            )

        for issue in tolerance_issues:
            esc_act = getattr(issue, "escalated_action", None)
            if esc_act:
                conflicts.append(
                    ConflictTrace(
                        rule_kind="METROLOGY_TOLERANCE_ESCALATION",
                        requested_action=requested_action,
                        enforced_action=mandatory_action,
                        detail=getattr(issue, "message", ""),
                    )
                )

        if requested_action is None:
            return mandatory_action, tuple(conflicts)

        req_rank = ACTION_RANK.get(requested_action, 0)
        mand_rank = ACTION_RANK.get(mandatory_action, 0)
        if req_rank < mand_rank:
            conflicts.append(
                ConflictTrace(
                    rule_kind="SAFETY_OVERRIDE",
                    requested_action=requested_action,
                    enforced_action=mandatory_action,
                    detail=(
                        f"Requested {requested_action} overridden by mandatory {mandatory_action} "
                        f"under {spec.spec_version} ({highest_severity.value})"
                    ),
                )
            )
            return mandatory_action, tuple(conflicts)

        if req_rank > mand_rank:
            conflicts.append(
                ConflictTrace(
                    rule_kind="OPERATOR_PRECAUTION_ESCALATION",
                    requested_action=requested_action,
                    enforced_action=requested_action,
                    detail=(
                        f"Operator escalated precautionary action from {mandatory_action} to {requested_action}"
                    ),
                )
            )
            return requested_action, tuple(conflicts)

        return mandatory_action, tuple(conflicts)

    @staticmethod
    def _map_validation_quarantine_reason(issues: tuple[object, ...]) -> QuarantineReason:
        for issue in issues:
            if not getattr(issue, "quarantine_required", False):
                continue
            code = getattr(issue, "code", None)
            if code == ViolationCode.UNKNOWN_DEFECT_CODE:
                return QuarantineReason.UNKNOWN_DEFECT_CODE
            if code == ViolationCode.DEPRECATED_DEFECT_CODE:
                return QuarantineReason.DEPRECATED_DEFECT_CODE
            if code == ViolationCode.UNKNOWN_BODY_ZONE:
                return QuarantineReason.UNKNOWN_BODY_ZONE
            if code == ViolationCode.SPEC_VERSION_MISMATCH:
                return QuarantineReason.SPEC_VERSION_MISMATCH
        return QuarantineReason.VALIDATION_REJECTED
