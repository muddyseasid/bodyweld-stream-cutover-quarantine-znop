"""Unit tests for station_feed_buffer."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bodyweld_qc_parser.station_feed_buffer import (
    BackpressureOverflowError,
    BackpressureState,
    BufferQuotaConfig,
    StationFeedBuffer,
)
from bodyweld_qc_parser.weld_session_store import WeldSessionStore


class TestStationFeedBuffer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WeldSessionStore(Path(self._tmp.name) / "store.sqlite3")
        self.active_spec = self.store.get_active_spec()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_vin_isolation_and_ordered_drain(self) -> None:
        buf = StationFeedBuffer(self.active_spec)
        buf.push("VIN-A", "ST-01", b"part1-")
        buf.push("VIN-B", "ST-02", b"other-stream")
        buf.push("VIN-A", "ST-01", b"part2")

        self.assertEqual(buf.drain("VIN-A", max_bytes=6), b"part1-")
        self.assertEqual(buf.drain("VIN-B"), b"other-stream")
        self.assertEqual(buf.drain("VIN-A"), b"part2")
        self.assertEqual(buf.drain("VIN-A"), b"")
        self.assertEqual(buf.global_pending_bytes, 0)

    def test_bounded_buffer_backpressure_and_compaction_growth(self) -> None:
        quota = BufferQuotaConfig(per_vin_max_bytes=2048, compact_threshold_bytes=512)
        buf = StationFeedBuffer(self.active_spec, quota=quota)
        chunk = b"W" * 300
        for _ in range(40):
            buf.push("VIN-COMPACT", "ST-04", chunk)
            drained = buf.drain("VIN-COMPACT", max_bytes=300)
            self.assertEqual(len(drained), 300)
        telemetry = buf.get_telemetry("VIN-COMPACT")
        self.assertIsNotNone(telemetry)
        assert telemetry is not None
        self.assertEqual(telemetry.pending_bytes, 0)
        self.assertEqual(telemetry.backing_capacity_bytes, 0)
        self.assertGreaterEqual(telemetry.compaction_count, 20)
        self.assertEqual(telemetry.total_received_bytes, 12000)
        self.assertEqual(telemetry.total_drained_bytes, 12000)

    def test_high_watermark_and_overflow_rejection(self) -> None:
        quota = BufferQuotaConfig(per_vin_max_bytes=100, high_watermark_ratio=0.75)
        buf = StationFeedBuffer(self.active_spec, quota=quota)
        r1 = buf.push("VIN-HW", "ST-01", b"x" * 70)
        self.assertEqual(r1.backpressure, BackpressureState.NORMAL)
        r2 = buf.push("VIN-HW", "ST-01", b"y" * 10)
        self.assertEqual(r2.backpressure, BackpressureState.HIGH_WATERMARK)
        with self.assertRaises(BackpressureOverflowError) as ctx:
            buf.push("VIN-HW", "ST-01", b"z" * 25)
        self.assertEqual(ctx.exception.vin, "VIN-HW")
        self.assertEqual(ctx.exception.max_bytes, 100)

    def test_global_quota_evicts_idle_non_inflight_vin(self) -> None:
        quota = BufferQuotaConfig(per_vin_max_bytes=200, global_max_bytes=250)
        buf = StationFeedBuffer(self.active_spec, quota=quota)
        buf.push("VIN-IDLE", "ST-01", b"a" * 120)
        buf.push("VIN-BUSY", "ST-02", b"b" * 100)
        buf.set_in_flight("VIN-BUSY", True)

        res = buf.push("VIN-NEW", "ST-03", b"c" * 100)
        self.assertIn("VIN-IDLE", res.evicted_vins)
        self.assertIsNone(buf.get_telemetry("VIN-IDLE"))
        self.assertIsNotNone(buf.get_telemetry("VIN-BUSY"))
        self.assertEqual(buf.global_pending_bytes, 200)

    def test_spec_version_upgrade_invalidates_uncommitted_buffer(self) -> None:
        buf = StationFeedBuffer(self.active_spec)
        buf.push("VIN-OLD", "ST-01", b"```weld-ticket\n{\"spot_id\": \"WP-1\"")
        buf.set_in_flight("VIN-OLD", True)
        buf.bind_vin("VIN-CLEAN", "ST-02")

        new_spec = self.store.switch_active_spec("GBW-2025.1", self.active_spec.lock_revision)
        drops = buf.on_spec_version_changed(new_spec)

        self.assertEqual(len(drops), 1)
        self.assertEqual(drops[0].vin, "VIN-OLD")
        self.assertEqual(drops[0].stale_spec_version, "GBW-2026.1")
        self.assertEqual(drops[0].new_spec_version, "GBW-2025.1")
        self.assertTrue(drops[0].had_in_flight_frame)
        self.assertEqual(buf.global_pending_bytes, 0)
        tel = buf.get_telemetry("VIN-OLD")
        self.assertIsNotNone(tel)
        assert tel is not None
        self.assertEqual(tel.spec_version, "GBW-2025.1")
        self.assertFalse(tel.in_flight_frame)

    def test_peek_and_mark_eof_preserve_unread_bytes(self) -> None:
        buf = StationFeedBuffer(self.active_spec)
        buf.push("VIN-PEEK", "ST-05", b"abcdef123456")
        self.assertEqual(buf.peek("VIN-PEEK", max_bytes=4), b"abcd")
        buf.mark_eof("VIN-PEEK")
        self.assertEqual(buf.drain("VIN-PEEK"), b"abcdef123456")
        self.assertTrue(buf.remove_vin("VIN-PEEK"))
        self.assertFalse(buf.remove_vin("VIN-PEEK"))

    def test_linear_scaling_under_repeated_small_pushes_and_drains(self) -> None:
        quota = BufferQuotaConfig(per_vin_max_bytes=8192, compact_threshold_bytes=1024)
        buf = StationFeedBuffer(self.active_spec, quota=quota)
        buf.push("VIN-LIN", "ST-08", b"A" * 1500)
        collected = bytearray()
        for _ in range(150):
            buf.push("VIN-LIN", "ST-08", b"B" * 37)
            collected.extend(buf.drain("VIN-LIN", max_bytes=37))
        collected.extend(buf.drain("VIN-LIN"))
        self.assertEqual(len(collected), 1500 + 150 * 37)
        tel = buf.get_telemetry("VIN-LIN")
        self.assertIsNotNone(tel)
        assert tel is not None
        self.assertGreaterEqual(tel.compaction_count, 2)


if __name__ == "__main__":
    unittest.main()
