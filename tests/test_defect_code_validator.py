"""Unit tests for defect_code_validator."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bodyweld_qc_parser.defect_code_validator import (
    DefectCodeValidator,
    DefectSeverity,
    ViolationCode,
    parse_metrology_number,
)
from bodyweld_qc_parser.weld_session_store import WeldSessionStore


class TestDefectCodeValidator(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WeldSessionStore(Path(self._tmp.name) / "val.sqlite3")
        self.validator = DefectCodeValidator()
        self.spec_2026 = self.store.get_spec("GBW-2026.1")
        self.spec_2025 = self.store.get_spec("GBW-2025.1")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_tolerance_and_versioned_defect_code_rules(self) -> None:
        # BW-MARK-09 is valid in GBW-2025.1, deprecated in GBW-2026.1
        item = [{"spot_id": "WP-1", "zone": "A_PILLAR", "defect_code": "BW-MARK-09", "nugget_mm": 4.3}]
        rep_old = self.validator.validate_ticket("T-OLD", item, self.spec_2025)
        rep_new = self.validator.validate_ticket("T-NEW", item, self.spec_2026)

        self.assertFalse(rep_old.quarantine_required)
        self.assertEqual(rep_old.required_min_action, "ADVISORY_LOG")
        self.assertTrue(rep_new.quarantine_required)
        self.assertEqual(rep_new.issues[0].code, ViolationCode.DEPRECATED_DEFECT_CODE)

    def test_metrology_thousand_separator_and_kn_unit_conversion(self) -> None:
        self.assertAlmostEqual(parse_metrology_number("3,250.5 N", "n") or 0.0, 3250.5)
        self.assertAlmostEqual(parse_metrology_number("3.2 kN", "n") or 0.0, 3200.0)
        self.assertAlmostEqual(parse_metrology_number("4.85 mm", "mm") or 0.0, 4.85)
        self.assertAlmostEqual(parse_metrology_number("18.5%", "%") or 0.0, 18.5)
        with self.assertRaises(ValueError):
            parse_metrology_number("4.5 mm", "n")

    def test_unknown_and_deprecated_defect_codes_require_quarantine(self) -> None:
        rep = self.validator.validate_ticket(
            "T-UNK",
            [{"spot_id": "WP-2", "zone": "FLOOR_PAN", "defect_code": "BW-NO-SUCH-99"}],
            self.spec_2026,
        )
        self.assertTrue(rep.quarantine_required)
        self.assertEqual(rep.issues[0].code, ViolationCode.UNKNOWN_DEFECT_CODE)

    def test_unknown_zone_and_declared_spec_mismatch_rejected(self) -> None:
        rep = self.validator.validate_ticket(
            "T-ZONE",
            [{"spot_id": "WP-3", "zone": "TRUNK_LID", "defect_code": "BW-SPAT-03"}],
            self.spec_2026,
            declared_spec_version="GBW-2025.1",
        )
        self.assertTrue(rep.quarantine_required)
        codes = {i.code for i in rep.issues}
        self.assertIn(ViolationCode.SPEC_VERSION_MISMATCH, codes)
        self.assertIn(ViolationCode.UNKNOWN_BODY_ZONE, codes)

    def test_undersized_nugget_escalates_major_and_critical_tiers(self) -> None:
        # A_PILLAR min is 4.6mm in GBW-2026.1; 4.2mm -> MAJOR/REWORK_SPOT_ADD, 3.5mm -> CRITICAL/HOLD_LINE
        rep_major = self.validator.validate_ticket(
            "T-NUG-1",
            [{"spot_id": "WP-A1", "zone": "A_PILLAR", "defect_code": "BW-SPAT-03", "nugget_mm": 4.2}],
            self.spec_2026,
        )
        self.assertFalse(rep_major.quarantine_required)
        self.assertEqual(rep_major.highest_severity, DefectSeverity.MAJOR)
        self.assertEqual(rep_major.required_min_action, "REWORK_SPOT_ADD")

        rep_crit = self.validator.validate_ticket(
            "T-NUG-2",
            [{"spot_id": "WP-A2", "zone": "A_PILLAR", "defect_code": "BW-SPAT-03", "nugget_mm": 3.5}],
            self.spec_2026,
        )
        self.assertEqual(rep_crit.highest_severity, DefectSeverity.CRITICAL)
        self.assertEqual(rep_crit.required_min_action, "HOLD_LINE")

    def test_cosmetic_count_cap_escalation_and_clamp_force_bounds(self) -> None:
        rep = self.validator.validate_ticket(
            "T-CAP",
            [
                {
                    "spot_id": "WP-S1",
                    "zone": "FLOOR_PAN",
                    "defect_code": "BW-SPAT-03",
                    "defect_count": 4,
                    "sheet_gap_mm": 0.40,
                    "indentation_pct": 28.0,
                    "force_n": "1,200 N",
                }
            ],
            self.spec_2026,
        )
        codes = {i.code for i in rep.issues}
        self.assertIn(ViolationCode.COSMETIC_COUNT_EXCEEDED, codes)
        self.assertIn(ViolationCode.SHEET_GAP_EXCEEDED, codes)
        self.assertIn(ViolationCode.INDENTATION_EXCEEDED, codes)
        self.assertIn(ViolationCode.CLAMP_FORCE_OUT_OF_RANGE, codes)
        self.assertEqual(rep.highest_severity, DefectSeverity.CRITICAL)
        self.assertEqual(rep.required_min_action, "HOLD_LINE")

    def test_invalid_numeric_and_nan_fields_rejected_cleanly(self) -> None:
        rep = self.validator.validate_ticket(
            "T-NAN",
            [{"spot_id": "WP-X", "zone": "FLOOR_PAN", "defect_code": "BW-SPAT-03", "nugget_mm": float("nan")}],
            self.spec_2026,
        )
        self.assertTrue(rep.quarantine_required)
        self.assertEqual(rep.issues[0].code, ViolationCode.INVALID_NUMERIC_FIELD)


if __name__ == "__main__":
    unittest.main()
