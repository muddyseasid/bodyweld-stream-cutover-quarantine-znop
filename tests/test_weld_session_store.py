"""Unit tests for weld_session_store."""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from bodyweld_qc_parser.weld_session_store import (
    IdempotencyConflictError,
    OptimisticLockError,
    SessionState,
    SpecNotFoundError,
    StaleSpecCommitError,
    WeldSessionStore,
)


class TestWeldSessionStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "sessions.sqlite3"
        self.store = WeldSessionStore(self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_wal_mode_and_default_specs_seeded(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(str(mode).lower(), "wal")
        active = self.store.get_active_spec()
        self.assertEqual(active.spec_version, "GBW-2026.1")
        self.assertEqual(len(self.store.list_specs()), 2)

    def test_optimistic_lock_conflict_and_idempotent_release_commit(self) -> None:
        active = self.store.get_active_spec()
        self.store.bind_or_get_session("LBVSTR0000000001", "ST-01")

        first = self.store.commit_release_decision(
            idempotency_key="IDEM-100",
            vin="LBVSTR0000000001",
            station_id="ST-01",
            ticket_id="T-100",
            expected_spec_version=active.spec_version,
            expected_lock_revision=active.lock_revision,
            decision="HOLD_LINE",
            severity="CRITICAL",
            defect_codes=("BW-COLD-01",),
            conflicts=("SAFETY_OVERRIDE: test",),
            payload_sha256="sha-100",
        )
        retry = self.store.commit_release_decision(
            idempotency_key="IDEM-100",
            vin="LBVSTR0000000001",
            station_id="ST-01",
            ticket_id="T-100",
            expected_spec_version=active.spec_version,
            expected_lock_revision=active.lock_revision,
            decision="HOLD_LINE",
            severity="CRITICAL",
            defect_codes=("BW-COLD-01",),
            conflicts=("SAFETY_OVERRIDE: test",),
            payload_sha256="sha-100",
        )
        self.assertFalse(first.deduplicated)
        self.assertTrue(retry.deduplicated)
        self.assertEqual(first.release_id, retry.release_id)

        # Optimistic lock rejects stale expected_lock_revision on spec switch
        with self.assertRaises(OptimisticLockError):
            self.store.switch_active_spec("GBW-2025.1", expected_lock_revision=active.lock_revision + 99)

    def test_idempotency_key_payload_mismatch_raises_conflict(self) -> None:
        active = self.store.get_active_spec()
        self.store.bind_or_get_session("LBVSTR0000000002", "ST-02")
        self.store.commit_release_decision(
            idempotency_key="IDEM-200",
            vin="LBVSTR0000000002",
            station_id="ST-02",
            ticket_id="T-200",
            expected_spec_version=active.spec_version,
            expected_lock_revision=active.lock_revision,
            decision="ADVISORY_LOG",
            severity="COSMETIC",
            defect_codes=("BW-SPAT-03",),
            conflicts=(),
            payload_sha256="digest-A",
        )
        with self.assertRaises(IdempotencyConflictError):
            self.store.commit_release_decision(
                idempotency_key="IDEM-200",
                vin="LBVSTR0000000002",
                station_id="ST-02",
                ticket_id="T-200",
                expected_spec_version=active.spec_version,
                expected_lock_revision=active.lock_revision,
                decision="HOLD_LINE",
                severity="CRITICAL",
                defect_codes=("BW-COLD-01",),
                conflicts=(),
                payload_sha256="digest-B",
            )

    def test_spec_switch_marks_old_vin_sessions_stale_and_blocks_dirty_commit(self) -> None:
        old = self.store.get_active_spec()
        self.store.bind_or_get_session("LBVSTR0000000003", "ST-03")
        new_spec = self.store.switch_active_spec("GBW-2025.1", expected_lock_revision=old.lock_revision)
        self.assertEqual(new_spec.lock_revision, old.lock_revision + 1)

        sess = self.store.list_sessions("LBVSTR0000000003")[0]
        self.assertEqual(sess.status, SessionState.STALE_ISOLATED)

        with self.assertRaises(StaleSpecCommitError):
            self.store.commit_release_decision(
                idempotency_key="IDEM-DIRTY",
                vin="LBVSTR0000000003",
                station_id="ST-03",
                ticket_id="T-DIRTY",
                expected_spec_version=old.spec_version,
                expected_lock_revision=old.lock_revision,
                decision="RELEASE_GATE",
                severity="COSMETIC",
                defect_codes=("BW-SPAT-03",),
                conflicts=(),
                payload_sha256="digest-dirty",
            )

    def test_register_custom_spec_and_rollback_to_prior_version(self) -> None:
        base = self.store.get_spec("GBW-2026.1")
        custom_rules = base.to_dict()
        custom_rules["max_sheet_gap_mm"] = 0.25
        created = self.store.register_spec("GBW-2026.2", custom_rules, activate=True)
        self.assertEqual(created.spec_version, "GBW-2026.2")
        self.assertTrue(created.is_active)

        rolled = self.store.switch_active_spec("GBW-2025.1", expected_lock_revision=created.lock_revision)
        self.assertEqual(rolled.spec_version, "GBW-2025.1")
        with self.assertRaises(SpecNotFoundError):
            self.store.switch_active_spec("GBW-9999.9", expected_lock_revision=rolled.lock_revision)

    def test_session_progress_optimistic_lock_and_filter_queries(self) -> None:
        s1 = self.store.bind_or_get_session("LBVSTR0000000004", "ST-04")
        s2 = self.store.update_session_progress("LBVSTR0000000004", 128, 64, s1.session_revision)
        self.assertEqual(s2.bytes_consumed, 128)
        self.assertEqual(s2.chars_consumed, 64)
        self.assertEqual(s2.session_revision, s1.session_revision + 1)
        with self.assertRaises(OptimisticLockError):
            self.store.update_session_progress("LBVSTR0000000004", 10, 5, s1.session_revision)

    def test_concurrent_threads_commit_distinct_vins_safely(self) -> None:
        active = self.store.get_active_spec()
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            vin = f"LBVTHR0000000{idx:03d}"
            try:
                self.store.bind_or_get_session(vin, f"ST-{idx % 4}")
                self.store.commit_release_decision(
                    idempotency_key=f"IDEM-THR-{idx}",
                    vin=vin,
                    station_id=f"ST-{idx % 4}",
                    ticket_id=f"T-THR-{idx}",
                    expected_spec_version=active.spec_version,
                    expected_lock_revision=active.lock_revision,
                    decision="ADVISORY_LOG",
                    severity="COSMETIC",
                    defect_codes=("BW-SPAT-03",),
                    conflicts=(),
                    payload_sha256=f"sha-thr-{idx}",
                )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.store.list_releases()), 12)


if __name__ == "__main__":
    unittest.main()
