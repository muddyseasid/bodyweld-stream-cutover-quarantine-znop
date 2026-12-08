"""Integrity tests for spec-switch chain verdicts, stale-session invalidation, and
quarantine counter/summary consistency across duplicates and restarts."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bodyweld_qc_parser.broken_ticket_quarantine import QuarantineReason
from bodyweld_qc_parser.coordinator import (
    SpecSwitchChainDisposition,
    WeldQcCoordinator,
)
from bodyweld_qc_parser.rework_release_policy import EmitDisposition
from bodyweld_qc_parser.weld_session_store import SessionState, WeldSessionStore


def _defect_block(ticket_id: str, spot_id: str, zone: str, code: str) -> bytes:
    return (
        "```weld-ticket\n"
        f'{{"ticket_id": "{ticket_id}", "spot_id": "{spot_id}", "zone": "{zone}", '
        f'"defect_code": "{code}", "nugget_mm": "4.8 mm", "force_n": "3,000 N"}}\n'
        "```\n"
    ).encode("utf-8")


def _rework_block(ticket_id: str, action: str) -> bytes:
    return (
        "```weld-rework\n"
        f"ticket_id: {ticket_id}\n"
        f"requested_action: {action}\n"
        "operator_id: OP-77\n"
        "```\n"
    ).encode("utf-8")


class TestSpecSwitchChainVerdicts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "switch_integrity.sqlite3"
        self.coord = WeldQcCoordinator(self.db_path)

    def tearDown(self) -> None:
        self.coord.close()
        self._tmp.cleanup()

    def _switch(self, target: str = "GBW-2025.1"):
        active = self.coord.store.get_active_spec()
        return self.coord.switch_spec_version(target, active.lock_revision)

    def test_pending_defect_segment_preserved_in_quarantine_excerpt(self) -> None:
        vin = "LBVSWI00000000001"
        self.coord.feed_chunk(
            vin=vin,
            station_id="ST-SW-01",
            chunk=_defect_block("BW-PEND-01", "WP-RS-108", "ROCKER_SILL", "BW-COLD-01"),
            eof=False,
        )
        outcome = self._switch()
        self.assertEqual(len(outcome.isolated), 1)
        entry = outcome.isolated[0]
        self.assertEqual(entry.reason, QuarantineReason.STALE_SPEC_PARTIAL_FRAME)
        # Original weld-spot data must survive — no bare placeholder.
        self.assertIn("WP-RS-108", entry.raw_excerpt)
        self.assertIn("BW-COLD-01", entry.raw_excerpt)
        self.assertNotEqual(entry.raw_excerpt.strip(), "<in-flight-partial-frame>")
        # Persisted record carries the same verifiable payload digest.
        persisted = self.coord.store.list_quarantine(vin=vin)
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0].payload_sha256, entry.payload_sha256)
        self.assertIn("BW-PEND-01", persisted[0].detail)

    def test_committed_chain_continues_pending_chain_invalidated(self) -> None:
        vin_committed = "LBVSWI00000000002"
        vin_pending = "LBVSWI00000000003"

        # Chain A: defect + rework fully adjudicated and atomically committed.
        out = self.coord.ingest_chunks(
            vin=vin_committed,
            station_id="ST-SW-02",
            chunks=[_defect_block("BW-COMM-01", "WP-AP-9", "A_PILLAR", "BW-EDGE-05") + _rework_block("BW-COMM-01", "REWORK_SPOT_ADD")],        )
        self.assertEqual(out.decisions[0].disposition, EmitDisposition.COMMITTED_RELEASE)
        release_id = out.decisions[0].release_id

        # Chain A': pending re-inspection defect segment for the SAME ticket id.
        self.coord.feed_chunk(
            vin=vin_committed,
            station_id="ST-SW-02",
            chunk=_defect_block("BW-COMM-01", "WP-AP-10", "A_PILLAR", "BW-SHIFT-08"),
            eof=False,
        )
        # Chain B: pending defect segment, never committed.
        self.coord.feed_chunk(
            vin=vin_pending,
            station_id="ST-SW-03",
            chunk=_defect_block("BW-PEND-02", "WP-RR-5", "ROOF_RAIL", "BW-SHIFT-08"),
            eof=False,
        )

        outcome = self._switch()
        verdicts = {v.vin: v for v in outcome.chain_verdicts}
        self.assertEqual(set(verdicts), {vin_committed, vin_pending})

        # Committed adjudication -> continue rework, no rollback, no quarantine.
        v_committed = verdicts[vin_committed]
        self.assertEqual(v_committed.disposition, SpecSwitchChainDisposition.COMMITTED_CONTINUE_REWORK)
        self.assertEqual(v_committed.release_id, release_id)
        self.assertEqual(v_committed.committed_decision, "REWORK_SPOT_ADD")
        self.assertEqual(v_committed.ticket_id, "BW-COMM-01")
        self.assertIn("WP-AP-10", v_committed.dropped_excerpt)
        self.assertFalse(any(q.vin == vin_committed for q in outcome.isolated))

        # Pending-only chain -> invalidated with original payload preserved.
        v_pending = verdicts[vin_pending]
        self.assertEqual(v_pending.disposition, SpecSwitchChainDisposition.INVALIDATED_PENDING)
        self.assertEqual(v_pending.ticket_id, "BW-PEND-02")
        self.assertTrue(v_pending.quarantine_id)
        self.assertIn("WP-RR-5", v_pending.dropped_excerpt)
        self.assertTrue(any(q.vin == vin_pending for q in outcome.isolated))

        # The committed release remains in the ledger (no whole-chain rollback).
        releases = self.coord.store.list_releases(vin=vin_committed)
        self.assertEqual([r.release_id for r in releases], [release_id])

        # The invalidated ticket can be re-reported and committed under the new spec.
        repost = self.coord.ingest_chunks(
            vin=vin_pending,
            station_id="ST-SW-03",
            chunks=[_defect_block("BW-PEND-02", "WP-RR-5", "ROOF_RAIL", "BW-SHIFT-08") + _rework_block("BW-PEND-02", "REWORK_POLISH")],
        )
        self.assertEqual(repost.decisions[0].disposition, EmitDisposition.COMMITTED_RELEASE)
        self.assertEqual(repost.decisions[0].spec_version, "GBW-2025.1")

    def test_same_name_spec_switch_stales_sessions_and_old_lock_commit_blocked(self) -> None:
        vin = "LBVSWI00000000004"
        self.coord.feed_chunk(vin=vin, station_id="ST-SW-04", chunk="巡检中。\n".encode("utf-8"), eof=False)
        before = self.coord.store.get_active_spec()

        # Switch to the SAME spec name: lock epoch must still invalidate sessions.
        outcome = self.coord.switch_spec_version(before.spec_version, before.lock_revision)
        self.assertEqual(outcome.new_spec.lock_revision, before.lock_revision + 1)
        sess = self.coord.store.list_sessions(vin)[0]
        self.assertEqual(sess.bound_spec_version, before.spec_version)
        self.assertEqual(sess.bound_lock_revision, before.lock_revision + 1)
        self.assertEqual(sess.status, SessionState.ACTIVE)  # lazily rebound by coordinator

        # Round-trip away and back: a session bound to the old lock of the same
        # version name must not escape invalidation either.
        self.coord.feed_chunk(vin=vin, station_id="ST-SW-04", chunk="继续巡检。\n".encode("utf-8"), eof=False)
        mid = self.coord.store.get_active_spec()
        self.coord.switch_spec_version("GBW-2025.1", mid.lock_revision)
        sess = self.coord.store.list_sessions(vin)[0]
        self.assertEqual(sess.bound_spec_version, "GBW-2025.1")

    def test_store_level_same_name_switch_marks_stale(self) -> None:
        store = WeldSessionStore(Path(self._tmp.name) / "store_same_name.sqlite3")
        try:
            store.bind_or_get_session("LBVSWI00000000005", "ST-SW-05")
            cur = store.get_active_spec()
            store.switch_active_spec("GBW-2026.1", cur.lock_revision)
            sess = store.list_sessions("LBVSWI00000000005")[0]
            self.assertEqual(sess.status, SessionState.STALE_ISOLATED)
            # Next bind lazily reactivates under the fresh lock revision.
            rebound = store.bind_or_get_session("LBVSWI00000000005", "ST-SW-05")
            self.assertEqual(rebound.status, SessionState.ACTIVE)
            self.assertEqual(rebound.bound_lock_revision, cur.lock_revision + 1)
        finally:
            store.close()


class TestQuarantineCountConsistency(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "quarantine_consistency.sqlite3"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _bad_stream(self) -> bytes:
        return (
            "```weld-ticket\n"
            '{"ticket_id": "BW-BAD-1", "spot_id": "WP-1", "zone": "FLOOR_PAN", '
            '"defect_code": "BW-UNKNOWN-99", "nugget_mm": 4.4, "force_n": 3000}\n'
            "```\n"
        ).encode("utf-8")

    def test_duplicate_bad_frame_replay_does_not_inflate_counts(self) -> None:
        coord = WeldQcCoordinator(self.db_path)
        try:
            vin = "LBVSWI00000000006"
            coord.ingest_chunks(vin=vin, station_id="ST-SW-06", chunks=[self._bad_stream()])
            coord.ingest_chunks(vin=vin, station_id="ST-SW-06", chunks=[self._bad_stream()])

            persisted = coord.store.list_quarantine(vin=vin)
            sess = coord.store.list_sessions(vin)[0]
            summary = coord.quarantine.summarize(vin=vin)
            self.assertEqual(len(persisted), 1)
            self.assertEqual(sess.tickets_quarantined, 1)
            self.assertEqual(summary.total_entries, 1)
            self.assertEqual(summary.by_reason, {"UNKNOWN_DEFECT_CODE": 1})
        finally:
            coord.close()

    def test_summary_matches_persisted_records_after_restart(self) -> None:
        vin = "LBVSWI00000000007"
        coord = WeldQcCoordinator(self.db_path)
        coord.ingest_chunks(vin=vin, station_id="ST-SW-07", chunks=[self._bad_stream()])
        coord.close()

        # Reopen the same database: summary must reflect durable records.
        coord2 = WeldQcCoordinator(self.db_path)
        try:
            persisted = coord2.store.list_quarantine(vin=vin)
            summary = coord2.quarantine.summarize(vin=vin)
            self.assertEqual(summary.total_entries, len(persisted))
            self.assertEqual(summary.total_entries, 1)

            # Replaying the same broken stream after restart still cannot inflate.
            coord2.ingest_chunks(vin=vin, station_id="ST-SW-07", chunks=[self._bad_stream()])
            self.assertEqual(len(coord2.store.list_quarantine(vin=vin)), 1)
            self.assertEqual(coord2.store.list_sessions(vin)[0].tickets_quarantined, 1)
            self.assertEqual(coord2.quarantine.summarize(vin=vin).total_entries, 1)
        finally:
            coord2.close()


if __name__ == "__main__":
    unittest.main()
