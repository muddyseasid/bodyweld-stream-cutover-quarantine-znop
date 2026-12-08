"""Unit tests for rework_release_policy."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from bodyweld_qc_parser.broken_ticket_quarantine import QuarantineReason
from bodyweld_qc_parser.coordinator import WeldQcCoordinator
from bodyweld_qc_parser.rework_release_policy import EmitDisposition, ReworkReleasePolicy
from bodyweld_qc_parser.ticket_stage_fsm import ParsedTicketPayload, StageEvent, StageEventKind, TicketStage
from bodyweld_qc_parser.weld_session_store import WeldSessionStore


def _ticket_event(
    ticket_id: str,
    defects: list[dict],
    requested_action: str | None = None,
    idempotency_key: str | None = None,
    declared_spec: str | None = None,
) -> StageEvent:
    payload = ParsedTicketPayload(
        ticket_id=ticket_id,
        vin="LBVPOL0000000001",
        station_id="ST-POL-01",
        declared_spec_version=declared_spec,
        defects=tuple(defects),
        requested_action=requested_action,
        idempotency_key=idempotency_key,
    )
    digest = hashlib.sha256(f"{ticket_id}:{defects}:{requested_action}".encode("utf-8")).hexdigest()
    return StageEvent(
        seq_no=1,
        kind=StageEventKind.TICKET_READY,
        stage=TicketStage.SUMMARY_PROSE,
        start_char=0,
        end_char=80,
        start_byte=0,
        end_byte=90,
        payload_sha256=digest,
        text="ticket",
        ticket=payload,
    )


class TestReworkReleasePolicy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "policy.sqlite3"
        self.store = WeldSessionStore(self.db_path)
        self.store.bind_or_get_session("LBVPOL0000000001", "ST-POL-01")
        self.policy = ReworkReleasePolicy(store=self.store)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_early_emit_cosmetic_vs_withheld_structural_summary(self) -> None:
        spec = self.store.get_active_spec()
        safe_ev = StageEvent(
            seq_no=1,
            kind=StageEventKind.SUMMARY_NOTE,
            stage=TicketStage.SUMMARY_PROSE,
            start_char=0,
            end_char=20,
            start_byte=0,
            end_byte=36,
            payload_sha256="abc",
            text="门槛梁外观 `BW-SPAT-03` 轻微飞溅。",
            inline_codes=("BW-SPAT-03",),
        )
        risky_ev = StageEvent(
            seq_no=2,
            kind=StageEventKind.SUMMARY_NOTE,
            stage=TicketStage.SUMMARY_PROSE,
            start_char=21,
            end_char=45,
            start_byte=37,
            end_byte=72,
            payload_sha256="def",
            text="A柱焊点疑似虚焊 `BW-COLD-01`，请复查。",
            inline_codes=("BW-COLD-01",),
        )
        r_safe = self.policy.evaluate_summary_note(vin="LBVPOL0000000001", station_id="ST-POL-01", spec=spec, event=safe_ev)
        r_risky = self.policy.evaluate_summary_note(vin="LBVPOL0000000001", station_id="ST-POL-01", spec=spec, event=risky_ev)

        self.assertEqual(r_safe.disposition, EmitDisposition.EARLY_ADVISORY)
        self.assertEqual(r_risky.disposition, EmitDisposition.HELD_FOR_FULL_BLOCK)
        self.assertIn("Deferred", r_risky.hold_reason)

    def test_conflicting_release_and_structural_defect_resolves_to_hold_line(self) -> None:
        spec = self.store.get_active_spec()
        ev = _ticket_event(
            "T-CONFLICT-1",
            [{"spot_id": "WP-A1", "zone": "A_PILLAR", "defect_code": "BW-COLD-01", "nugget_mm": 3.6}],
            requested_action="RELEASE_GATE",
        )
        res = self.policy.arbitrate_and_commit(
            vin="LBVPOL0000000001",
            station_id="ST-POL-01",
            bound_spec_version=spec.spec_version,
            bound_lock_revision=spec.lock_revision,
            event=ev,
        )
        self.assertEqual(res.disposition, EmitDisposition.COMMITTED_RELEASE)
        self.assertEqual(res.decision, "HOLD_LINE")
        self.assertEqual(res.severity, "CRITICAL")
        rule_kinds = {c.rule_kind for c in res.conflicts}
        self.assertIn("SAFETY_OVERRIDE", rule_kinds)
        self.assertIn("METROLOGY_TOLERANCE_ESCALATION", rule_kinds)

    def test_operator_precautionary_escalation_honored(self) -> None:
        spec = self.store.get_active_spec()
        ev = _ticket_event(
            "T-PRECAUTION",
            [{"spot_id": "WP-F1", "zone": "FLOOR_PAN", "defect_code": "BW-SHIFT-08", "nugget_mm": 4.4}],
            requested_action="HOLD_LINE",
        )
        res = self.policy.arbitrate_and_commit(
            vin="LBVPOL0000000001",
            station_id="ST-POL-01",
            bound_spec_version=spec.spec_version,
            bound_lock_revision=spec.lock_revision,
            event=ev,
        )
        self.assertEqual(res.decision, "HOLD_LINE")
        self.assertTrue(any(c.rule_kind == "OPERATOR_PRECAUTION_ESCALATION" for c in res.conflicts))

    def test_spec_version_switch_isolates_stale_partial_frame(self) -> None:
        coord_db = Path(self._tmp.name) / "coord_stale.sqlite3"
        coord = WeldQcCoordinator(coord_db)
        try:
            # Feed incomplete frame under GBW-2026.1
            coord.feed_chunk(
                vin="LBVSTALE00000001",
                station_id="ST-09",
                chunk=b"```weld-ticket\n{\"ticket_id\": \"HALF-1\", \"spot_id\": \"WP-9\", ",
                eof=False,
            )
            active = coord.store.get_active_spec()
            new_spec, isolated = coord.switch_spec_version("GBW-2025.1", active.lock_revision)
            self.assertEqual(new_spec.spec_version, "GBW-2025.1")
            self.assertEqual(len(isolated), 1)
            self.assertEqual(isolated[0].reason, QuarantineReason.STALE_SPEC_PARTIAL_FRAME)

            # Also verify direct policy commit with old lock revision is quarantined
            ev = _ticket_event(
                "T-STALE-DIRECT",
                [{"spot_id": "WP-1", "zone": "FLOOR_PAN", "defect_code": "BW-SPAT-03"}],
                requested_action="ADVISORY_LOG",
            )
            direct_res = coord.policy.arbitrate_and_commit(
                vin="LBVSTALE00000001",
                station_id="ST-09",
                bound_spec_version="GBW-2026.1",
                bound_lock_revision=active.lock_revision,
                event=ev,
            )
            self.assertEqual(direct_res.disposition, EmitDisposition.QUARANTINED)
            self.assertEqual(direct_res.quarantine_reason, QuarantineReason.STALE_SPEC_PARTIAL_FRAME.value)
        finally:
            coord.close()

    def test_mixed_cosmetic_and_critical_defects_record_escalation_trace(self) -> None:
        spec = self.store.get_active_spec()
        ev = _ticket_event(
            "T-MIXED",
            [
                {"spot_id": "WP-1", "zone": "ROCKER_SILL", "defect_code": "BW-SPAT-03", "nugget_mm": 4.5},
                {"spot_id": "WP-2", "zone": "A_PILLAR", "defect_code": "BW-CRACK-07", "nugget_mm": 4.7},
            ],
            requested_action="ADVISORY_LOG",
        )
        res = self.policy.arbitrate_and_commit(
            vin="LBVPOL0000000001",
            station_id="ST-POL-01",
            bound_spec_version=spec.spec_version,
            bound_lock_revision=spec.lock_revision,
            event=ev,
        )
        self.assertEqual(res.decision, "SCRAP_SHELL")
        kinds = {c.rule_kind for c in res.conflicts}
        self.assertIn("MULTI_SEVERITY_ESCALATION", kinds)
        self.assertIn("SAFETY_OVERRIDE", kinds)

    def test_invalid_defect_code_quarantined_without_release_commit(self) -> None:
        spec = self.store.get_active_spec()
        ev = _ticket_event(
            "T-INVALID",
            [{"spot_id": "WP-3", "zone": "FLOOR_PAN", "defect_code": "BW-UNKNOWN-88"}],
            requested_action="RELEASE_GATE",
        )
        res = self.policy.arbitrate_and_commit(
            vin="LBVPOL0000000001",
            station_id="ST-POL-01",
            bound_spec_version=spec.spec_version,
            bound_lock_revision=spec.lock_revision,
            event=ev,
        )
        self.assertEqual(res.disposition, EmitDisposition.QUARANTINED)
        self.assertEqual(res.quarantine_reason, QuarantineReason.UNKNOWN_DEFECT_CODE.value)
        self.assertEqual(len(self.store.list_releases(vin="LBVPOL0000000001")), 0)

    def test_idempotent_retry_and_digest_conflict_handling(self) -> None:
        spec = self.store.get_active_spec()
        ev1 = _ticket_event(
            "T-IDEM",
            [{"spot_id": "WP-4", "zone": "FLOOR_PAN", "defect_code": "BW-SPAT-03"}],
            requested_action="ADVISORY_LOG",
            idempotency_key="IDEM-KEY-1",
        )
        first = self.policy.arbitrate_and_commit(
            vin="LBVPOL0000000001",
            station_id="ST-POL-01",
            bound_spec_version=spec.spec_version,
            bound_lock_revision=spec.lock_revision,
            event=ev1,
        )
        second = self.policy.arbitrate_and_commit(
            vin="LBVPOL0000000001",
            station_id="ST-POL-01",
            bound_spec_version=spec.spec_version,
            bound_lock_revision=spec.lock_revision,
            event=ev1,
        )
        ev_diff = _ticket_event(
            "T-IDEM",
            [{"spot_id": "WP-4", "zone": "FLOOR_PAN", "defect_code": "BW-COLD-01"}],
            requested_action="HOLD_LINE",
            idempotency_key="IDEM-KEY-1",
        )
        conflict = self.policy.arbitrate_and_commit(
            vin="LBVPOL0000000001",
            station_id="ST-POL-01",
            bound_spec_version=spec.spec_version,
            bound_lock_revision=spec.lock_revision,
            event=ev_diff,
        )
        self.assertEqual(first.disposition, EmitDisposition.COMMITTED_RELEASE)
        self.assertEqual(second.disposition, EmitDisposition.DEDUPLICATED_RELEASE)
        self.assertEqual(first.release_id, second.release_id)
        self.assertEqual(conflict.disposition, EmitDisposition.QUARANTINED)
        self.assertEqual(conflict.quarantine_reason, QuarantineReason.IDEMPOTENCY_CONFLICT.value)


if __name__ == "__main__":
    unittest.main()
