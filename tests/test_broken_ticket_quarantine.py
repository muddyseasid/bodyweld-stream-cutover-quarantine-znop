"""Unit tests for broken_ticket_quarantine."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bodyweld_qc_parser.broken_ticket_quarantine import BrokenTicketQuarantine, QuarantineReason
from bodyweld_qc_parser.coordinator import WeldQcCoordinator
from bodyweld_qc_parser.rework_release_policy import EmitDisposition
from bodyweld_qc_parser.ticket_stage_fsm import StageEvent, StageEventKind, TicketStage
from bodyweld_qc_parser.weld_session_store import WeldSessionStore


class TestBrokenTicketQuarantine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "quarantine.sqlite3"
        self.store = WeldSessionStore(self.db_path)
        self.store.bind_or_get_session("LBVQRT0000000001", "ST-QRT-01")
        self.quarantine = BrokenTicketQuarantine(store=self.store)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_quarantine_unclosed_frame_and_resync_next_ticket(self) -> None:
        coord = WeldQcCoordinator(Path(self._tmp.name) / "coord_q.sqlite3")
        try:
            stream = (
                "```weld-ticket\n"
                '{"ticket_id": "BROKEN-EOF", "spot_id": "WP-1", "defect_code": "BW-COLD-01"\n'
                "===RESYNC===\n"
                "```weld-ticket\n"
                '{"ticket_id": "VALID-AFTER", "spot_id": "WP-2", "zone": "FLOOR_PAN", '
                '"defect_code": "BW-SPAT-03", "nugget_mm": 4.4, "force_n": 3000}\n'
                "```\n"
            ).encode("utf-8")
            out = coord.ingest_chunks(vin="LBVQRT0000000002", station_id="ST-QRT-02", chunks=[stream[i : i + 1] for i in range(len(stream))])
            self.assertEqual(len(out.quarantines), 1)
            self.assertEqual(out.quarantines[0].reason, QuarantineReason.UNCLOSED_FENCE)
            self.assertEqual(len(out.decisions), 1)
            self.assertEqual(out.decisions[0].ticket_id, "VALID-AFTER")
            self.assertEqual(out.decisions[0].disposition, EmitDisposition.COMMITTED_RELEASE)
        finally:
            coord.close()

    def test_resync_raw_stream_locates_banner_and_fence_boundaries(self) -> None:
        damaged = b"garbage-half-json-bytes\n===RESYNC===\n```weld-ticket\n{}\n```\n"
        r1 = self.quarantine.resync_raw_stream(damaged, from_offset=0)
        self.assertTrue(r1.found)
        self.assertEqual(r1.marker_kind, "RESYNC_BANNER")
        self.assertTrue(damaged[r1.resume_byte_offset :].startswith(b"===RESYNC==="))

        r2 = self.quarantine.resync_raw_stream(damaged, from_offset=r1.resume_byte_offset + 12)
        self.assertTrue(r2.found)
        self.assertEqual(r2.marker_kind, "WELD_TICKET_FENCE")
        self.assertTrue(damaged[r2.resume_byte_offset :].startswith(b"```weld-ticket"))

    def test_deterministic_quarantine_id_and_deduplication(self) -> None:
        fault = StageEvent(
            seq_no=3,
            kind=StageEventKind.STAGE_FAULT,
            stage=TicketStage.SUMMARY_PROSE,
            start_char=10,
            end_char=42,
            start_byte=12,
            end_byte=48,
            payload_sha256="deadbeef01234567",
            text='{"broken": true',
            fault_code="MALFORMED_JSON",
            fault_detail="Expecting property name",
        )
        e1 = self.quarantine.quarantine_stage_fault(
            vin="LBVQRT0000000001",
            station_id="ST-QRT-01",
            spec_version="GBW-2026.1",
            event=fault,
        )
        e2 = self.quarantine.quarantine_stage_fault(
            vin="LBVQRT0000000001",
            station_id="ST-QRT-01",
            spec_version="GBW-2026.1",
            event=fault,
        )
        self.assertEqual(e1.quarantine_id, e2.quarantine_id)
        self.assertEqual(len(self.quarantine.list_entries("LBVQRT0000000001")), 1)

    def test_quarantine_stale_bytes_persists_to_sqlite_store(self) -> None:
        entry = self.quarantine.quarantine_stale_bytes(
            vin="LBVQRT0000000001",
            station_id="ST-QRT-01",
            stale_spec_version="GBW-2026.1",
            new_spec_version="GBW-2025.1",
            dropped_bytes=b"```weld-ticket\n{\"ticket_id\": \"STALE\"",
            start_char=18,
        )
        self.assertEqual(entry.reason, QuarantineReason.STALE_SPEC_PARTIAL_FRAME)
        persisted = self.quarantine.list_persisted("LBVQRT0000000001")
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0].quarantine_id, entry.quarantine_id)

    def test_summary_aggregates_reasons_and_recovery_counts(self) -> None:
        self.quarantine.record(
            vin="LBVQRT0000000001",
            station_id="ST-QRT-01",
            spec_version="GBW-2026.1",
            reason=QuarantineReason.PAYLOAD_OVERFLOW,
            detail="exceeded 32KiB",
            start_char=0,
            end_char=100,
            payload_sha256="hash1",
            raw_excerpt="x" * 300,
            recovered=True,
        )
        self.quarantine.record(
            vin="LBVQRT0000000001",
            station_id="ST-QRT-01",
            spec_version="GBW-2026.1",
            reason=QuarantineReason.UNKNOWN_DEFECT_CODE,
            detail="unknown code",
            start_char=101,
            end_char=150,
            payload_sha256="hash2",
            raw_excerpt="y",
            recovered=False,
        )
        summary = self.quarantine.summarize("LBVQRT0000000001")
        self.assertEqual(summary.total_entries, 2)
        self.assertEqual(summary.recovered_count, 1)
        self.assertEqual(summary.unrecovered_count, 1)
        self.assertEqual(summary.by_reason["PAYLOAD_OVERFLOW"], 1)
        self.assertEqual(summary.by_reason["UNKNOWN_DEFECT_CODE"], 1)

    def test_resync_raw_stream_returns_eof_when_no_marker_present(self) -> None:
        raw = b"corrupted payload without any frame boundary"
        res = self.quarantine.resync_raw_stream(raw)
        self.assertFalse(res.found)
        self.assertEqual(res.marker_kind, "EOF")
        self.assertEqual(res.resume_byte_offset, len(raw))
        self.assertEqual(res.skipped_bytes, len(raw))


if __name__ == "__main__":
    unittest.main()
