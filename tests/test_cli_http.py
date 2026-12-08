"""Integration tests for CLI subcommands and live ThreadingHTTPServer endpoints."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from bodyweld_qc_parser.cli import main as cli_main
from bodyweld_qc_parser.http_api import create_server


def _http_json(url: str, method: str = "GET", payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestCliAndHttpApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.server = create_server("127.0.0.1", 0, self.data_dir / "srv")
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.coordinator.close()
        self.server.server_close()
        self._thread.join(timeout=3)
        self._tmp.cleanup()

    def test_cli_demo_returns_ok_and_valid_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["demo", "--data-dir", str(self.data_dir / "cli_demo")])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["active_spec_after_switch"], "GBW-2025.1")
        self.assertGreaterEqual(data["persisted_releases_total"], 3)
        self.assertGreaterEqual(len(data["stale_frames_isolated_on_spec_switch"]), 1)

    def test_cli_bench_measures_throughput_and_peak_memory(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["bench", "--items", "60", "--data-dir", str(self.data_dir / "cli_bench")])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["items"], 60)
        self.assertEqual(data["committed_count"], 60)
        self.assertGreater(data["throughput_tickets_per_sec"], 0)
        self.assertGreater(data["peak_memory_kib"], 0)

    def test_cli_fuzz_verifies_three_way_equivalence_and_recovery(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["fuzz", "--seed", "7", "--iterations", "10", "--data-dir", str(self.data_dir / "cli_fuzz")])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["equivalence_checks_passed"], 10)
        self.assertTrue(data["invariants"]["arbitrary_split_three_way_equal"])
        self.assertTrue(data["invariants"]["adversarial_stream_recovered"])
        self.assertTrue(data["invariants"]["spec_switch_stale_frame_isolated"])

    def test_http_healthz_routes_and_specs_endpoints(self) -> None:
        st_h, health = _http_json(f"{self.base_url}/healthz")
        self.assertEqual(st_h, 200)
        self.assertTrue(health["ok"])
        self.assertEqual(health["active_spec_version"], "GBW-2026.1")

        st_r, routes = _http_json(f"{self.base_url}/routes")
        self.assertEqual(st_r, 200)
        paths = {r["path"] for r in routes["routes"]}
        self.assertIn("/api/v1/streams/ingest", paths)
        self.assertIn("/api/v1/specs/switch", paths)

        st_s, specs = _http_json(f"{self.base_url}/api/v1/specs")
        self.assertEqual(st_s, 200)
        self.assertEqual(len(specs["specs"]), 2)

    def test_http_ingest_stream_and_query_releases_and_sessions(self) -> None:
        stream_text = (
            "工位复检：门槛梁 `BW-SPAT-03` 轻微飞溅。\n"
            "```weld-ticket\n"
            '{"ticket_id": "HTTP-01", "spot_id": "WP-H1", "zone": "A_PILLAR", '
            '"defect_code": "BW-COLD-01", "nugget_mm": 3.5, "force_n": "2,400 N", '
            '"requested_action": "RELEASE_GATE"}\n'
            "```\n"
        )
        st, res = _http_json(
            f"{self.base_url}/api/v1/streams/ingest",
            method="POST",
            payload={
                "vin": "LBVHTTP000000001",
                "station_id": "ST-HTTP-01",
                "stream_text": stream_text,
                "chunk_size": 7,
                "eof": True,
            },
        )
        self.assertEqual(st, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["result"]["decisions"][0]["decision"], "HOLD_LINE")

        st_rel, rel = _http_json(f"{self.base_url}/api/v1/releases?vin=LBVHTTP000000001")
        self.assertEqual(st_rel, 200)
        self.assertEqual(rel["count"], 1)

        st_ses, ses = _http_json(f"{self.base_url}/api/v1/sessions?vin=LBVHTTP000000001")
        self.assertEqual(st_ses, 200)
        self.assertEqual(len(ses["sessions"]), 1)

    def test_http_spec_switch_optimistic_lock_and_stale_quarantine(self) -> None:
        # Leave an uncommitted partial frame in flight
        st_part, _ = _http_json(
            f"{self.base_url}/api/v1/streams/ingest",
            method="POST",
            payload={
                "vin": "LBVHTTP000000002",
                "station_id": "ST-HTTP-02",
                "stream_text": '```weld-ticket\n{"ticket_id": "HALF-HTTP", ',
                "eof": False,
            },
        )
        self.assertEqual(st_part, 200)

        # Wrong lock revision returns 409 Conflict
        st_conflict, _ = _http_json(
            f"{self.base_url}/api/v1/specs/switch",
            method="POST",
            payload={"target_version": "GBW-2025.1", "expected_lock_revision": 999},
        )
        self.assertEqual(st_conflict, 409)

        # Correct lock revision switches spec and quarantines stale frame
        _, health = _http_json(f"{self.base_url}/healthz")
        st_sw, sw = _http_json(
            f"{self.base_url}/api/v1/specs/switch",
            method="POST",
            payload={"target_version": "GBW-2025.1", "expected_lock_revision": health["lock_revision"]},
        )
        self.assertEqual(st_sw, 200)
        self.assertEqual(sw["active_spec"]["spec_version"], "GBW-2025.1")
        self.assertEqual(len(sw["isolated_stale_frames"]), 1)

        st_q, q = _http_json(f"{self.base_url}/api/v1/quarantine?vin=LBVHTTP000000002")
        self.assertEqual(st_q, 200)
        self.assertEqual(q["count"], 1)

    def test_http_error_handling_for_bad_payload_and_backpressure(self) -> None:
        st_bad, _ = _http_json(f"{self.base_url}/api/v1/streams/ingest", method="POST", payload={"vin": ""})
        self.assertEqual(st_bad, 400)

        st_404, _ = _http_json(f"{self.base_url}/api/v1/no-such-endpoint")
        self.assertEqual(st_404, 404)

        huge_text = "x" * 70000
        st_429, err = _http_json(
            f"{self.base_url}/api/v1/streams/ingest",
            method="POST",
            payload={"vin": "LBVHUGE000000001", "station_id": "ST-HUGE", "stream_text": huge_text},
        )
        self.assertEqual(st_429, 429)
        self.assertFalse(err["ok"])


if __name__ == "__main__":
    unittest.main()
