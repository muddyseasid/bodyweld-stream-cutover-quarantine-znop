"""HTTP API server for body-in-white welding QC ticket stream parsing and release control."""

from __future__ import annotations

import json
import random
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from bodyweld_qc_parser.coordinator import WeldQcCoordinator, slice_bytes_random
from bodyweld_qc_parser.station_feed_buffer import BackpressureOverflowError
from bodyweld_qc_parser.weld_session_store import OptimisticLockError, SpecNotFoundError

ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness and active welding spec status"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP routes"},
    {"method": "GET", "path": "/api/v1/specs", "summary": "List welding process specifications and active lock revision"},
    {"method": "POST", "path": "/api/v1/specs/switch", "summary": "Switch or roll back active spec version with optimistic lock"},
    {"method": "POST", "path": "/api/v1/streams/ingest", "summary": "Ingest a VIN inspection ticket stream and issue release decisions"},
    {"method": "GET", "path": "/api/v1/releases", "summary": "Query committed assembly release and line-stop orders"},
    {"method": "GET", "path": "/api/v1/quarantine", "summary": "Query isolated malformed or stale welding ticket records"},
    {"method": "GET", "path": "/api/v1/sessions", "summary": "Inspect persisted VIN sessions and buffer telemetry"},
]


class WeldQcHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound to a shared WeldQcCoordinator instance."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], coordinator: WeldQcCoordinator) -> None:
        self.coordinator = coordinator
        super().__init__(server_address, WeldQcRequestHandler)


class WeldQcRequestHandler(BaseHTTPRequestHandler):
    """JSON REST request handler for bodyweld_qc_parser."""

    server: WeldQcHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length_header = self.headers.get("Content-Length", "0")
        try:
            content_length = int(length_header)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if content_length < 0 or content_length > 2 * 1024 * 1024:
            raise ValueError("Request body size out of allowed range")
        raw = self.rfile.read(content_length) if content_length > 0 else b"{}"
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON request payload must be an object")
        return data

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        coord = self.server.coordinator

        if path == "/healthz":
            spec = coord.store.get_active_spec()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "service": "bodyweld_qc_parser",
                    "active_spec_version": spec.spec_version,
                    "lock_revision": spec.lock_revision,
                    "global_pending_bytes": coord.feed_buffer.global_pending_bytes,
                },
            )
            return

        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"ok": True, "routes": ROUTE_CATALOG})
            return

        if path == "/api/v1/specs":
            active = coord.store.get_active_spec()
            specs = [s.to_dict() for s in coord.store.list_specs()]
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "active_spec_version": active.spec_version,
                    "lock_revision": active.lock_revision,
                    "specs": specs,
                },
            )
            return

        if path == "/api/v1/releases":
            vin = query.get("vin", [None])[0]
            spec_ver = query.get("spec_version", [None])[0]
            rows = [r.to_dict() for r in coord.store.list_releases(vin=vin, spec_version=spec_ver)]
            self._send_json(HTTPStatus.OK, {"ok": True, "count": len(rows), "releases": rows})
            return

        if path == "/api/v1/quarantine":
            vin = query.get("vin", [None])[0]
            rows = [q.to_dict() for q in coord.store.list_quarantine(vin=vin)]
            summary = coord.quarantine.summarize(vin=vin).to_dict()
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "count": len(rows), "summary": summary, "records": rows},
            )
            return

        if path == "/api/v1/sessions":
            vin = query.get("vin", [None])[0]
            sessions = [s.to_dict() for s in coord.store.list_sessions(vin=vin)]
            buffers = [b.to_dict() for b in coord.feed_buffer.list_telemetry()]
            if vin:
                buffers = [b for b in buffers if b["vin"] == vin]
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "sessions": sessions, "buffers": buffers},
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown route: {path}"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        coord = self.server.coordinator

        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        if path == "/api/v1/specs/switch":
            target = str(body.get("target_version") or "").strip()
            expected_rev = body.get("expected_lock_revision")
            if not target:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "target_version is required"})
                return
            if expected_rev is not None:
                try:
                    expected_rev = int(expected_rev)
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "expected_lock_revision must be int"})
                    return
            try:
                switch_outcome = coord.switch_spec_version(target, expected_rev)
            except SpecNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                return
            except OptimisticLockError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "active_spec": switch_outcome.new_spec.to_dict(),
                    "isolated_stale_frames": [item.to_dict() for item in switch_outcome.isolated],
                    "chain_verdicts": [item.to_dict() for item in switch_outcome.chain_verdicts],
                },
            )
            return

        if path == "/api/v1/streams/ingest":
            vin = str(body.get("vin") or "").strip()
            station_id = str(body.get("station_id") or "ST-BIW-01").strip()
            payload_text = body.get("stream_text")
            if not vin or not isinstance(payload_text, str):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "Both vin and stream_text (string) are required"},
                )
                return
            raw_bytes = payload_text.encode("utf-8")
            chunk_size = body.get("chunk_size")
            eof = bool(body.get("eof", True))
            idem_key = str(body["idempotency_key"]).strip() if body.get("idempotency_key") else None

            try:
                if chunk_size is not None and int(chunk_size) > 0:
                    step = int(chunk_size)
                    chunks = [raw_bytes[i : i + step] for i in range(0, len(raw_bytes), step)]
                    if eof:
                        outcome = coord.ingest_chunks(
                            vin=vin,
                            station_id=station_id,
                            chunks=chunks,
                            override_idempotency_key=idem_key,
                        )
                    else:
                        outcome = coord.feed_chunk(
                            vin=vin,
                            station_id=station_id,
                            chunk=raw_bytes,
                            eof=False,
                            override_idempotency_key=idem_key,
                        )
                elif body.get("random_split_seed") is not None and eof:
                    rng = random.Random(int(body["random_split_seed"]))
                    outcome = coord.ingest_chunks(
                        vin=vin,
                        station_id=station_id,
                        chunks=slice_bytes_random(raw_bytes, rng, 1, 17),
                        override_idempotency_key=idem_key,
                    )
                else:
                    outcome = coord.feed_chunk(
                        vin=vin,
                        station_id=station_id,
                        chunk=raw_bytes,
                        eof=eof,
                        override_idempotency_key=idem_key,
                    )
            except BackpressureOverflowError as exc:
                self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": str(exc)})
                return

            self._send_json(HTTPStatus.OK, {"ok": True, "result": outcome.to_dict()})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown route: {path}"})


def create_server(host: str, port: int, data_dir: str | Path) -> WeldQcHttpServer:
    """Create a configured ThreadingHTTPServer backed by SQLite WAL in data_dir."""
    base = Path(data_dir)
    base.mkdir(parents=True, exist_ok=True)
    coordinator = WeldQcCoordinator(base / "bodyweld_qc.sqlite3")
    return WeldQcHttpServer((host, port), coordinator)
