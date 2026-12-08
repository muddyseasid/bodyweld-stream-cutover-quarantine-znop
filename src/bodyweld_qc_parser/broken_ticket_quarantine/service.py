"""Quarantine manager and byte-level resynchronization scanner for broken tickets."""

from __future__ import annotations

import hashlib
import re
import threading
from collections import Counter

from bodyweld_qc_parser.ticket_stage_fsm.contracts import StageEvent
from bodyweld_qc_parser.weld_session_store.contracts import PersistedQuarantineRow
from bodyweld_qc_parser.weld_session_store.service import WeldSessionStore

from .contracts import QuarantineEntry, QuarantineReason, QuarantineSummary, ResyncScanResult

_RESYNC_PATTERNS: tuple[tuple[str, re.Pattern[bytes]], ...] = (
    ("RESYNC_BANNER", re.compile(rb"(?:^|\r?\n)[ \t]*(?:===RESYNC===|---TICKET---|<<<RESYNC>>>)[ \t]*(?:\r?\n|$)")),
    ("WELD_TICKET_FENCE", re.compile(rb"(?:^|\r?\n) {0,3}(?:`{3,}|~{3,})weld-(?:ticket|defect|inspect|rework|action|release)\b")),
)

_REASON_LOOKUP: dict[str, QuarantineReason] = {r.value: r for r in QuarantineReason}


def _normalize_reason(code: str) -> QuarantineReason:
    upper = (code or "").strip().upper()
    if upper in _REASON_LOOKUP:
        return _REASON_LOOKUP[upper]
    if "DEFECT_CODE" in upper:
        return QuarantineReason.UNKNOWN_DEFECT_CODE
    if "ZONE" in upper:
        return QuarantineReason.UNKNOWN_BODY_ZONE
    if "SPEC" in upper:
        return QuarantineReason.SPEC_VERSION_MISMATCH
    if "OVERFLOW" in upper:
        return QuarantineReason.PAYLOAD_OVERFLOW
    if "FENCE" in upper:
        return QuarantineReason.UNCLOSED_FENCE
    return QuarantineReason.VALIDATION_REJECTED


def _make_quarantine_id(
    vin: str,
    spec_version: str,
    reason: QuarantineReason,
    start_char: int,
    end_char: int,
    payload_sha256: str,
) -> str:
    raw = f"{vin}|{spec_version}|{reason.value}|{start_char}:{end_char}|{payload_sha256}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:14].upper()
    return f"QRT-{digest}"


class BrokenTicketQuarantine:
    """Isolates damaged/rejected welding tickets and recovers clean frame boundaries."""

    def __init__(self, store: WeldSessionStore | None = None, excerpt_limit: int = 240) -> None:
        self._store = store
        self._excerpt_limit = excerpt_limit
        self._entries: list[QuarantineEntry] = []
        self._seen_ids: set[str] = set()
        self._lock = threading.RLock()

    def quarantine_stage_fault(
        self,
        *,
        vin: str,
        station_id: str,
        spec_version: str,
        event: StageEvent,
        recovered: bool = True,
    ) -> QuarantineEntry:
        reason = _normalize_reason(event.fault_code)
        return self.record(
            vin=vin,
            station_id=station_id,
            spec_version=spec_version,
            reason=reason,
            detail=event.fault_detail or event.fault_code,
            start_char=event.start_char,
            end_char=event.end_char,
            payload_sha256=event.payload_sha256,
            raw_excerpt=event.text,
            recovered=recovered,
        )

    def quarantine_stale_bytes(
        self,
        *,
        vin: str,
        station_id: str,
        stale_spec_version: str,
        new_spec_version: str,
        dropped_bytes: bytes,
        start_char: int = 0,
        pending_ticket_id: str | None = None,
    ) -> QuarantineEntry:
        digest = hashlib.sha256(dropped_bytes).hexdigest()
        excerpt = dropped_bytes.decode("utf-8", errors="replace")[: self._excerpt_limit]
        ticket_clause = f" (pending ticket {pending_ticket_id})" if pending_ticket_id else ""
        detail = (
            f"Isolated uncommitted partial frame{ticket_clause} ({len(dropped_bytes)} bytes) "
            f"bound to {stale_spec_version} after switch to {new_spec_version}"
        )
        return self.record(
            vin=vin,
            station_id=station_id,
            spec_version=stale_spec_version,
            reason=QuarantineReason.STALE_SPEC_PARTIAL_FRAME,
            detail=detail,
            start_char=start_char,
            end_char=start_char + len(excerpt),
            payload_sha256=digest,
            raw_excerpt=excerpt,
            recovered=True,
        )

    def record(
        self,
        *,
        vin: str,
        station_id: str,
        spec_version: str,
        reason: QuarantineReason | str,
        detail: str,
        start_char: int,
        end_char: int,
        payload_sha256: str,
        raw_excerpt: str,
        recovered: bool = True,
    ) -> QuarantineEntry:
        norm_reason = reason if isinstance(reason, QuarantineReason) else _normalize_reason(str(reason))
        clean_excerpt = raw_excerpt[: self._excerpt_limit]
        qid = _make_quarantine_id(vin, spec_version, norm_reason, start_char, end_char, payload_sha256)
        entry = QuarantineEntry(
            quarantine_id=qid,
            vin=vin,
            station_id=station_id,
            spec_version=spec_version,
            reason=norm_reason,
            detail=detail,
            start_char=start_char,
            end_char=end_char,
            payload_sha256=payload_sha256,
            raw_excerpt=clean_excerpt,
            recovered=recovered,
        )
        with self._lock:
            already_seen = entry.quarantine_id in self._seen_ids
            if not already_seen:
                self._seen_ids.add(entry.quarantine_id)
                self._entries.append(entry)
            if self._store is not None and not already_seen:
                # The store additionally dedupes by primary key across restarts, so a
                # replayed duplicate bad frame never double-counts persisted counters.
                self._store.record_quarantine(
                    quarantine_id=entry.quarantine_id,
                    vin=entry.vin,
                    station_id=entry.station_id,
                    spec_version=entry.spec_version,
                    reason_code=entry.reason.value,
                    detail=entry.detail,
                    start_char=entry.start_char,
                    end_char=entry.end_char,
                    payload_sha256=entry.payload_sha256,
                    raw_excerpt=entry.raw_excerpt,
                    recovered=entry.recovered,
                )
        return entry

    def resync_raw_stream(self, raw_bytes: bytes, from_offset: int = 0) -> ResyncScanResult:
        """Scan a damaged byte stream from offset to locate the next valid frame marker."""
        start = max(0, min(from_offset, len(raw_bytes)))
        window = raw_bytes[start:]
        best_pos: int | None = None
        best_kind = ""

        for kind, pattern in _RESYNC_PATTERNS:
            match = pattern.search(window)
            if match is None:
                continue
            pos = match.start()
            if window[pos : pos + 2] == b"\r\n":
                pos += 2
            elif window[pos : pos + 1] == b"\n":
                pos += 1
            if best_pos is None or pos < best_pos:
                best_pos = pos
                best_kind = kind

        if best_pos is None:
            return ResyncScanResult(
                found=False,
                resume_byte_offset=len(raw_bytes),
                marker_kind="EOF",
                skipped_bytes=len(window),
            )
        return ResyncScanResult(
            found=True,
            resume_byte_offset=start + best_pos,
            marker_kind=best_kind,
            skipped_bytes=best_pos,
        )

    def list_entries(self, vin: str | None = None) -> list[QuarantineEntry]:
        with self._lock:
            if vin:
                return [entry for entry in self._entries if entry.vin == vin]
            return list(self._entries)

    def list_persisted(self, vin: str | None = None) -> list[PersistedQuarantineRow]:
        if self._store is None:
            return []
        return self._store.list_quarantine(vin=vin)

    def summarize(self, vin: str | None = None) -> QuarantineSummary:
        if self._store is not None:
            # Aggregate from durable records so the summary stays consistent with the
            # persisted quarantine ledger even after a process restart.
            rows = self._store.list_quarantine(vin=vin)
            counts = Counter(row.reason_code for row in rows)
            recovered = sum(1 for row in rows if row.recovered)
            return QuarantineSummary(
                total_entries=len(rows),
                recovered_count=recovered,
                unrecovered_count=len(rows) - recovered,
                by_reason=dict(sorted(counts.items())),
            )
        entries = self.list_entries(vin=vin)
        counts = Counter(e.reason.value for e in entries)
        recovered = sum(1 for e in entries if e.recovered)
        return QuarantineSummary(
            total_entries=len(entries),
            recovered_count=recovered,
            unrecovered_count=len(entries) - recovered,
            by_reason=dict(sorted(counts.items())),
        )
