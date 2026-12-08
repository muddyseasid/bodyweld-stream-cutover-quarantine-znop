"""End-to-end streaming coordinator orchestrating all body-in-white weld QC modules."""

from __future__ import annotations

import hashlib
import json
import random
import tempfile
import threading
import time
import tracemalloc
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Iterable

from bodyweld_qc_parser.broken_ticket_quarantine import (
    BrokenTicketQuarantine,
    QuarantineEntry,
    QuarantineReason,
)
from bodyweld_qc_parser.defect_code_validator import DefectCodeValidator
from bodyweld_qc_parser.fence_block_lexer import FenceBlockLexer, LexerLimits
from bodyweld_qc_parser.rework_release_policy import (
    EarlyAdvisoryEvent,
    EmitDisposition,
    PolicyDecisionResult,
    ReworkReleasePolicy,
)
from bodyweld_qc_parser.station_feed_buffer import (
    BufferQuotaConfig,
    StaleFrameDrop,
    StationFeedBuffer,
)
from bodyweld_qc_parser.ticket_stage_fsm import StageEventKind, TicketStageFsm
from bodyweld_qc_parser.utf8_span_stitcher import Utf8SpanStitcher
from bodyweld_qc_parser.weld_session_store import ProcessSpecProfile, WeldSessionStore


@dataclass
class _VinPipeline:
    vin: str
    station_id: str
    bound_spec_version: str
    bound_lock_revision: int
    stitcher: Utf8SpanStitcher
    lexer: FenceBlockLexer
    fsm: TicketStageFsm
    unflushed_bytes: int = 0
    unflushed_chars: int = 0
    advisories: list[EarlyAdvisoryEvent] = field(default_factory=list)
    decisions: list[PolicyDecisionResult] = field(default_factory=list)
    quarantines: list[QuarantineEntry] = field(default_factory=list)


class SpecSwitchChainDisposition(str, Enum):
    """Per-chain verdict when a process-spec switch lands mid-flight."""

    COMMITTED_CONTINUE_REWORK = "COMMITTED_CONTINUE_REWORK"
    INVALIDATED_PENDING = "INVALIDATED_PENDING"


@dataclass(frozen=True)
class SpecSwitchChainVerdict:
    """Verifiable per-VIN chain outcome decided by atomic commit state at spec switch.

    A chain whose adjudication was already atomically committed continues rework
    under the committed decision (never rolled back); a still-pending chain is
    invalidated and quarantined with its original half-frame payload preserved.
    """

    vin: str
    station_id: str
    disposition: SpecSwitchChainDisposition
    ticket_id: str = ""
    release_id: str | None = None
    committed_decision: str = ""
    committed_spec_version: str = ""
    quarantine_id: str = ""
    payload_sha256: str = ""
    dropped_excerpt: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "vin": self.vin,
            "station_id": self.station_id,
            "disposition": self.disposition.value,
            "ticket_id": self.ticket_id,
            "release_id": self.release_id,
            "committed_decision": self.committed_decision,
            "committed_spec_version": self.committed_spec_version,
            "quarantine_id": self.quarantine_id,
            "payload_sha256": self.payload_sha256,
            "dropped_excerpt": self.dropped_excerpt,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class SpecSwitchOutcome:
    """Verifiable result of an atomic process-spec switch or rollback."""

    new_spec: ProcessSpecProfile
    isolated: tuple[QuarantineEntry, ...]
    chain_verdicts: tuple[SpecSwitchChainVerdict, ...]

    def __iter__(self):
        # Backward-compatible unpacking: new_spec, isolated = switch_spec_version(...)
        yield self.new_spec
        yield list(self.isolated)

    def to_dict(self) -> dict[str, Any]:
        return {
            "new_spec": self.new_spec.to_dict(),
            "isolated": [q.to_dict() for q in self.isolated],
            "chain_verdicts": [v.to_dict() for v in self.chain_verdicts],
        }


@dataclass(frozen=True)
class StreamIngestOutcome:
    """Aggregated deterministic output of streaming a chunk or full VIN ticket payload."""

    vin: str
    station_id: str
    spec_version: str
    spec_lock_revision: int
    bytes_processed: int
    chars_processed: int
    advisories: tuple[EarlyAdvisoryEvent, ...]
    decisions: tuple[PolicyDecisionResult, ...]
    quarantines: tuple[QuarantineEntry, ...]

    def canonical_dict(self) -> dict[str, Any]:
        """Deterministic snapshot suitable for chunk-split equivalence comparison."""
        return {
            "vin": self.vin,
            "station_id": self.station_id,
            "spec_version": self.spec_version,
            "spec_lock_revision": self.spec_lock_revision,
            "bytes_processed": self.bytes_processed,
            "chars_processed": self.chars_processed,
            "advisories": [a.to_dict() for a in self.advisories],
            "decisions": [
                {
                    "disposition": d.disposition.value,
                    "ticket_id": d.ticket_id,
                    "decision": d.decision,
                    "severity": d.severity,
                    "defect_codes": list(d.defect_codes),
                    "conflicts": [c.to_dict() for c in d.conflicts],
                    "quarantine_reason": d.quarantine_reason,
                    "payload_sha256": d.payload_sha256,
                    "start_char": d.start_char,
                    "end_char": d.end_char,
                }
                for d in self.decisions
            ],
            "quarantines": [q.to_dict() for q in self.quarantines],
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "vin": self.vin,
            "station_id": self.station_id,
            "spec_version": self.spec_version,
            "spec_lock_revision": self.spec_lock_revision,
            "bytes_processed": self.bytes_processed,
            "chars_processed": self.chars_processed,
            "advisories": [a.to_dict() for a in self.advisories],
            "decisions": [d.to_dict() for d in self.decisions],
            "quarantines": [q.to_dict() for q in self.quarantines],
        }


class WeldQcCoordinator:
    """Coordinates buffered ingestion, UTF-8 stitching, lexing, FSM, validation, and WAL commit."""

    def __init__(
        self,
        db_path: str | Path,
        quota: BufferQuotaConfig | None = None,
        lexer_limits: LexerLimits | None = None,
    ) -> None:
        self.store = WeldSessionStore(db_path)
        self.validator = DefectCodeValidator()
        self.quarantine = BrokenTicketQuarantine(store=self.store)
        self.policy = ReworkReleasePolicy(store=self.store, validator=self.validator)
        self._lexer_limits = lexer_limits or LexerLimits()
        self.feed_buffer = StationFeedBuffer(active_spec=self.store.get_active_spec(), quota=quota)
        self._pipelines: dict[str, _VinPipeline] = {}
        self._lock = threading.RLock()

    def close(self) -> None:
        self.store.close()

    def _get_or_create_pipeline(self, vin: str, station_id: str) -> _VinPipeline:
        active = self.store.get_active_spec()
        pipe = self._pipelines.get(vin)
        if pipe is None:
            self.store.bind_or_get_session(vin, station_id)
            self.feed_buffer.bind_vin(vin, station_id)
            pipe = _VinPipeline(
                vin=vin,
                station_id=station_id,
                bound_spec_version=active.spec_version,
                bound_lock_revision=active.lock_revision,
                stitcher=Utf8SpanStitcher(strip_bom=True, normalize_crlf=True),
                lexer=FenceBlockLexer(limits=self._lexer_limits),
                fsm=TicketStageFsm(vin=vin, station_id=station_id),
            )
            self._pipelines[vin] = pipe
        else:
            pipe.station_id = station_id
        return pipe

    def feed_chunk(
        self,
        *,
        vin: str,
        station_id: str,
        chunk: bytes,
        eof: bool = False,
        override_idempotency_key: str | None = None,
    ) -> StreamIngestOutcome:
        """Push one arbitrary byte slice for a VIN and process all newly complete stages."""
        with self._lock:
            pipe = self._get_or_create_pipeline(vin, station_id)
            self.feed_buffer.push(vin, station_id, chunk)
            drained = self.feed_buffer.drain(vin)

            advisories: list[EarlyAdvisoryEvent] = []
            decisions: list[PolicyDecisionResult] = []
            quarantines: list[QuarantineEntry] = []

            span = pipe.stitcher.feed(drained)
            tokens = pipe.lexer.feed_span(span)
            chars_delta = len(span.text)
            if eof:
                self.feed_buffer.mark_eof(vin)
                eof_span = pipe.stitcher.finish()
                chars_delta += len(eof_span.text)
                tokens.extend(pipe.lexer.feed_span(eof_span))

            events = pipe.fsm.feed_tokens(tokens)
            self.feed_buffer.set_in_flight(vin, pipe.lexer.in_fence or pipe.fsm.has_in_flight_state)

            pipe.unflushed_bytes += len(drained)
            pipe.unflushed_chars += chars_delta

            bound_spec = self.store.get_spec(pipe.bound_spec_version)
            for event in events:
                if event.kind == StageEventKind.SUMMARY_NOTE:
                    adv = self.policy.evaluate_summary_note(
                        vin=vin,
                        station_id=station_id,
                        spec=bound_spec,
                        event=event,
                    )
                    advisories.append(adv)
                    pipe.advisories.append(adv)
                elif event.kind == StageEventKind.STAGE_FAULT:
                    entry = self.quarantine.quarantine_stage_fault(
                        vin=vin,
                        station_id=station_id,
                        spec_version=pipe.bound_spec_version,
                        event=event,
                        recovered=True,
                    )
                    quarantines.append(entry)
                    pipe.quarantines.append(entry)
                elif event.kind == StageEventKind.TICKET_READY:
                    res = self.policy.arbitrate_and_commit(
                        vin=vin,
                        station_id=station_id,
                        bound_spec_version=pipe.bound_spec_version,
                        bound_lock_revision=pipe.bound_lock_revision,
                        event=event,
                        override_idempotency_key=override_idempotency_key,
                        bytes_delta=pipe.unflushed_bytes,
                        chars_delta=pipe.unflushed_chars,
                    )
                    decisions.append(res)
                    pipe.decisions.append(res)
                    if res.disposition == EmitDisposition.COMMITTED_RELEASE:
                        pipe.unflushed_bytes = 0
                        pipe.unflushed_chars = 0
                    elif res.disposition == EmitDisposition.QUARANTINED:
                        entry = self.quarantine.record(
                            vin=vin,
                            station_id=station_id,
                            spec_version=res.spec_version,
                            reason=res.quarantine_reason or QuarantineReason.VALIDATION_REJECTED,
                            detail=res.quarantine_detail,
                            start_char=res.start_char,
                            end_char=res.end_char,
                            payload_sha256=res.payload_sha256,
                            raw_excerpt=event.text,
                            recovered=True,
                        )
                        quarantines.append(entry)
                        pipe.quarantines.append(entry)

            should_checkpoint = eof or bool(quarantines) or pipe.unflushed_bytes >= 4096
            if should_checkpoint and (pipe.unflushed_bytes or pipe.unflushed_chars):
                session_rec = self.store.bind_or_get_session(vin, station_id)
                self.store.update_session_progress(
                    vin=vin,
                    bytes_delta=pipe.unflushed_bytes,
                    chars_delta=pipe.unflushed_chars,
                    expected_session_revision=session_rec.session_revision,
                )
                pipe.unflushed_bytes = 0
                pipe.unflushed_chars = 0

            if eof:
                pipe.stitcher.reset()
                pipe.lexer.reset()
                pipe.fsm.reset()
                self.feed_buffer.set_in_flight(vin, False)

            return StreamIngestOutcome(
                vin=vin,
                station_id=station_id,
                spec_version=pipe.bound_spec_version,
                spec_lock_revision=pipe.bound_lock_revision,
                bytes_processed=len(drained),
                chars_processed=chars_delta,
                advisories=tuple(advisories),
                decisions=tuple(decisions),
                quarantines=tuple(quarantines),
            )

    def ingest_chunks(
        self,
        *,
        vin: str,
        station_id: str,
        chunks: Iterable[bytes],
        override_idempotency_key: str | None = None,
    ) -> StreamIngestOutcome:
        """Feed an iterable of arbitrary chunks followed by EOF and combine outcomes."""
        all_advisories: list[EarlyAdvisoryEvent] = []
        all_decisions: list[PolicyDecisionResult] = []
        all_quarantines: list[QuarantineEntry] = []
        total_bytes = 0
        total_chars = 0
        last_spec = self.store.get_active_spec()
        spec_ver = last_spec.spec_version
        lock_rev = last_spec.lock_revision

        chunk_list = list(chunks)
        for idx, chunk in enumerate(chunk_list):
            is_last = idx == len(chunk_list) - 1
            out = self.feed_chunk(
                vin=vin,
                station_id=station_id,
                chunk=chunk,
                eof=is_last,
                override_idempotency_key=override_idempotency_key,
            )
            total_bytes += out.bytes_processed
            total_chars += out.chars_processed
            spec_ver = out.spec_version
            lock_rev = out.spec_lock_revision
            all_advisories.extend(out.advisories)
            all_decisions.extend(out.decisions)
            all_quarantines.extend(out.quarantines)

        if not chunk_list:
            out = self.feed_chunk(
                vin=vin,
                station_id=station_id,
                chunk=b"",
                eof=True,
                override_idempotency_key=override_idempotency_key,
            )
            spec_ver = out.spec_version
            lock_rev = out.spec_lock_revision

        return StreamIngestOutcome(
            vin=vin,
            station_id=station_id,
            spec_version=spec_ver,
            spec_lock_revision=lock_rev,
            bytes_processed=total_bytes,
            chars_processed=total_chars,
            advisories=tuple(all_advisories),
            decisions=tuple(all_decisions),
            quarantines=tuple(all_quarantines),
        )

    def switch_spec_version(
        self,
        target_version: str,
        expected_lock_revision: int | None = None,
    ) -> SpecSwitchOutcome:
        """Switch or roll back active welding process spec and isolate stale partial frames.

        Every in-flight chain on a stale VIN is dropped from the pipeline (epoch
        hygiene), then adjudicated by its atomic commit state: chains with an
        already-committed release continue rework under the committed decision and
        are never rolled back, while still-pending chains are invalidated and
        quarantined with the original half-frame payload fully preserved.
        """
        with self._lock:
            if expected_lock_revision is None:
                expected_lock_revision = self.store.get_active_spec().lock_revision
            new_spec = self.store.switch_active_spec(target_version, expected_lock_revision)
            buffer_drops: list[StaleFrameDrop] = self.feed_buffer.on_spec_version_changed(new_spec)
            drop_map = {drop.vin: drop for drop in buffer_drops}
            isolated: list[QuarantineEntry] = []
            verdicts: list[SpecSwitchChainVerdict] = []

            for vin, pipe in list(self._pipelines.items()):
                was_stale = (
                    pipe.bound_spec_version != new_spec.spec_version
                    or pipe.bound_lock_revision != new_spec.lock_revision
                )
                if not was_stale:
                    continue
                had_partial = pipe.lexer.in_fence or pipe.fsm.has_in_flight_state or vin in drop_map
                if had_partial:
                    dropped_raw = self._collect_half_frame_bytes(pipe, drop_map.get(vin))
                    dropped_sha256 = hashlib.sha256(dropped_raw).hexdigest()
                    dropped_excerpt = dropped_raw.decode("utf-8", errors="replace")[:240]
                    pending_ticket_id = pipe.fsm.pending_ticket_id
                    committed = (
                        self.store.find_release_by_ticket(vin, pending_ticket_id)
                        if pending_ticket_id
                        else None
                    )
                    if committed is not None:
                        # Adjudication already atomically committed: keep the release,
                        # continue rework under the committed decision, no rollback.
                        verdicts.append(
                            SpecSwitchChainVerdict(
                                vin=vin,
                                station_id=pipe.station_id,
                                disposition=SpecSwitchChainDisposition.COMMITTED_CONTINUE_REWORK,
                                ticket_id=pending_ticket_id or "",
                                release_id=committed.release_id,
                                committed_decision=committed.decision,
                                committed_spec_version=committed.spec_version,
                                payload_sha256=dropped_sha256,
                                dropped_excerpt=dropped_excerpt,
                                detail=(
                                    f"Adjudication {committed.release_id} ({committed.decision}) committed "
                                    f"under {committed.spec_version}@{committed.spec_revision}; rework "
                                    f"continues, uncommitted residual frame dropped without rollback"
                                ),
                            )
                        )
                    else:
                        # Never committed: invalidate the pending chain so it cannot
                        # mix old-epoch thresholds into the new spec, preserving the
                        # original weld-spot payload for audit and re-report.
                        entry = self.quarantine.quarantine_stale_bytes(
                            vin=vin,
                            station_id=pipe.station_id,
                            stale_spec_version=pipe.bound_spec_version,
                            new_spec_version=new_spec.spec_version,
                            dropped_bytes=dropped_raw,
                            start_char=pipe.stitcher.snapshot().chars_emitted,
                            pending_ticket_id=pending_ticket_id,
                        )
                        isolated.append(entry)
                        pipe.quarantines.append(entry)
                        verdicts.append(
                            SpecSwitchChainVerdict(
                                vin=vin,
                                station_id=pipe.station_id,
                                disposition=SpecSwitchChainDisposition.INVALIDATED_PENDING,
                                ticket_id=pending_ticket_id or "",
                                quarantine_id=entry.quarantine_id,
                                payload_sha256=entry.payload_sha256,
                                dropped_excerpt=dropped_excerpt,
                                detail=(
                                    "Pending chain never atomically committed; invalidated on "
                                    f"switch to {new_spec.spec_version} and quarantined as "
                                    f"{entry.quarantine_id}"
                                ),
                            )
                        )
                pipe.stitcher.reset()
                pipe.lexer.reset()
                pipe.fsm.reset()
                pipe.unflushed_bytes = 0
                pipe.unflushed_chars = 0
                pipe.bound_spec_version = new_spec.spec_version
                pipe.bound_lock_revision = new_spec.lock_revision
                self.store.bind_or_get_session(vin, pipe.station_id)
                self.feed_buffer.set_in_flight(vin, False)

            return SpecSwitchOutcome(
                new_spec=new_spec,
                isolated=tuple(isolated),
                chain_verdicts=tuple(verdicts),
            )

    @staticmethod
    def _collect_half_frame_bytes(pipe: _VinPipeline, drop: StaleFrameDrop | None) -> bytes:
        """Reassemble the original uncommitted half-frame in stream order.

        Concatenates the FSM-held defect segment awaiting rework, the lexer's
        currently open fence/line fragment, and any undrained buffer bytes so no
        original weld-spot data is replaced by a bare placeholder.
        """
        segments: list[bytes] = []
        fsm_pending = pipe.fsm.pending_defect_excerpt()
        if fsm_pending:
            segments.append(fsm_pending.encode("utf-8"))
        lexer_partial = pipe.lexer.partial_excerpt()
        if lexer_partial:
            segments.append(lexer_partial.encode("utf-8"))
        if drop is not None and drop.dropped_bytes:
            segments.append(drop.dropped_bytes)
        if not segments:
            return b"<in-flight-partial-frame>"
        return b"\n".join(segments)


def build_demo_stream_bytes() -> bytes:
    """Realistic multi-ticket body-in-white inspection stream with BOM, CJK, and mixed faults."""
    text = (
        "\ufeff工位 ST-BIW-04 视觉巡检：左侧门槛梁焊点 `BW-SPAT-03` 表面轻微飞溅，直径 ⌀4.8mm±0.1mm。\r\n"
        "```weld-ticket\r\n"
        '{"ticket_id": "BW-2026-0001", "spot_id": "WP-RS-108", "zone": "ROCKER_SILL", '
        '"defect_code": "BW-SPAT-03", "nugget_mm": "4.8 mm", "sheet_gap_mm": 0.18, '
        '"indentation_pct": "14%", "force_n": "3,250 N", "notes": "表面飞溅 \\"可控\\""}\r\n'
        "```\r\n"
        "A柱上加强板检测到疑似虚焊，等待结构块完整校验。\r\n"
        "```weld-ticket\r\n"
        "ticket_id: BW-2026-0002\r\n"
        "spot_id: WP-AP-204\r\n"
        "zone: A_PILLAR\r\n"
        "defect_code: BW-COLD-01\r\n"
        "nugget_mm: 3.4 mm\r\n"
        "force_n: 2,400 N\r\n"
        'notes: "冷焊核直径偏小 \\u710a点复检"\r\n'
        "```\r\n"
        "```weld-rework\r\n"
        "ticket_id: BW-2026-0002\r\n"
        "requested_action: RELEASE_GATE\r\n"
        "operator_id: OP-8821\r\n"
        "idempotency_key: IDEM-BW-2026-0002\r\n"
        "reason: 班组申请先放行至总装\r\n"
        "```\r\n"
        "```weld-ticket\r\n"
        '{"ticket_id": "BW-BAD-999", "spot_id": "WP-FL-01", "zone": "FLOOR_PAN", '
        '"defect_code": "BW-UNKNOWN-99"\r\n'
        "===RESYNC===\r\n"
        "续流恢复：底板纵梁复检正常，记录轻微压痕。\r\n"
        "```weld-ticket\r\n"
        '{"ticket_id": "BW-2026-0003", "spot_id": "WP-FL-309", "zone": "FLOOR_PAN", '
        '"defect_code": "BW-SHIFT-08", "nugget_mm": 4.4, "sheet_gap_mm": 0.22, '
        '"indentation_pct": 16.5, "force_n": "2,900 N", "requested_action": "REWORK_POLISH"}\r\n'
        "```\r\n"
    )
    return text.encode("utf-8")


def slice_bytes_random(raw: bytes, rng: random.Random, min_size: int = 1, max_size: int = 17) -> list[bytes]:
    chunks: list[bytes] = []
    idx = 0
    n = len(raw)
    while idx < n:
        step = rng.randint(min_size, max_size)
        chunks.append(raw[idx : idx + step])
        idx += step
    return chunks


def run_demo_workflow(data_dir: str | Path) -> dict[str, Any]:
    """Execute an end-to-end demonstration across VIN streams, retries, and spec switching."""
    db_file = Path(data_dir) / "demo_weld_qc.sqlite3"
    if db_file.exists():
        db_file.unlink()
    coord = WeldQcCoordinator(db_file)
    try:
        raw_stream = build_demo_stream_bytes()
        rng = random.Random(2026)
        outcome = coord.ingest_chunks(
            vin="LBVBIW2604000101",
            station_id="ST-BIW-04",
            chunks=slice_bytes_random(raw_stream, rng, 1, 13),
        )

        # Retry the structural cold-weld ticket with identical idempotency key
        retry_payload = (
            "```weld-ticket\n"
            "ticket_id: BW-2026-0002\n"
            "spot_id: WP-AP-204\n"
            "zone: A_PILLAR\n"
            "defect_code: BW-COLD-01\n"
            "nugget_mm: 3.4 mm\n"
            "force_n: 2,400 N\n"
            'notes: "冷焊核直径偏小 \\u710a点复检"\n'
            "```\n"
            "```weld-rework\n"
            "ticket_id: BW-2026-0002\n"
            "requested_action: RELEASE_GATE\n"
            "operator_id: OP-8821\n"
            "idempotency_key: IDEM-BW-2026-0002\n"
            "reason: 班组申请先放行至总装\n"
            "```\n"
        ).encode("utf-8")
        retry_outcome = coord.ingest_chunks(
            vin="LBVBIW2604000101",
            station_id="ST-BIW-04",
            chunks=[retry_payload],
        )

        # Feed partial uncommitted frame on another VIN, then switch spec to GBW-2025.1
        partial = b"```weld-ticket\n{\"ticket_id\": \"BW-STALE-01\", \"spot_id\": \"WP-01\", "
        coord.feed_chunk(vin="LBVBIW2604000202", station_id="ST-FRAMING-12", chunk=partial, eof=False)

        # Third VIN: fully adjudicated chain committed, then a pending re-inspection
        # defect segment for the same ticket still awaiting its rework block.
        committed_then_pending = (
            "```weld-ticket\n"
            '{"ticket_id": "BW-2026-0200", "spot_id": "WP-RR-071", "zone": "ROOF_RAIL", '
            '"defect_code": "BW-EDGE-05", "nugget_mm": "4.5 mm", "force_n": "3,000 N"}\n'
            "```\n"
            "```weld-rework\n"
            "ticket_id: BW-2026-0200\n"
            "requested_action: REWORK_SPOT_ADD\n"
            "operator_id: OP-3310\n"
            "```\n"
        ).encode("utf-8")
        coord.ingest_chunks(
            vin="LBVBIW2604000303",
            station_id="ST-FRAMING-13",
            chunks=[committed_then_pending],
        )
        pending_reinspect = (
            "```weld-ticket\n"
            '{"ticket_id": "BW-2026-0200", "spot_id": "WP-RR-072", "zone": "ROOF_RAIL", '
            '"defect_code": "BW-SHIFT-08", "nugget_mm": "4.6 mm", "force_n": "3,050 N"}\n'
            "```\n"
        ).encode("utf-8")
        coord.feed_chunk(
            vin="LBVBIW2604000303",
            station_id="ST-FRAMING-13",
            chunk=pending_reinspect,
            eof=False,
        )

        active = coord.store.get_active_spec()
        switch_outcome = coord.switch_spec_version("GBW-2025.1", active.lock_revision)
        switched_spec = switch_outcome.new_spec
        stale_isolated = list(switch_outcome.isolated)

        # New ticket under GBW-2025.1 accepts legacy BW-MARK-09 cleanly
        legacy_stream = (
            "```weld-ticket\n"
            '{"ticket_id": "BW-2025-0010", "spot_id": "WP-DR-11", "zone": "DOOR_RING", '
            '"defect_code": "BW-MARK-09", "nugget_mm": 4.1, "force_n": 2000}\n'
            "```\n"
        ).encode("utf-8")
        post_switch_outcome = coord.ingest_chunks(
            vin="LBVBIW2604000202",
            station_id="ST-FRAMING-12",
            chunks=[legacy_stream],
        )

        return {
            "ok": True,
            "active_spec_after_switch": switched_spec.spec_version,
            "primary_stream": {
                "vin": outcome.vin,
                "early_advisories": sum(1 for a in outcome.advisories if a.disposition == EmitDisposition.EARLY_ADVISORY),
                "held_notes": sum(1 for a in outcome.advisories if a.disposition == EmitDisposition.HELD_FOR_FULL_BLOCK),
                "decisions": [d.to_dict() for d in outcome.decisions],
                "quarantined": [q.to_dict() for q in outcome.quarantines],
            },
            "idempotent_retry": [d.to_dict() for d in retry_outcome.decisions],
            "stale_frames_isolated_on_spec_switch": [q.to_dict() for q in stale_isolated],
            "spec_switch_chain_verdicts": [v.to_dict() for v in switch_outcome.chain_verdicts],
            "post_switch_decisions": [d.to_dict() for d in post_switch_outcome.decisions],
            "persisted_releases_total": len(coord.store.list_releases()),
            "persisted_quarantine_total": len(coord.store.list_quarantine()),
        }
    finally:
        coord.close()


def run_benchmark(items: int = 600, data_dir: str | Path | None = None) -> dict[str, Any]:
    """Benchmark streaming throughput, P95 latency, and peak traced memory."""
    items = max(10, int(items))
    with tempfile.TemporaryDirectory(prefix="bw_bench_") as tmp:
        base = Path(data_dir) if data_dir else Path(tmp)
        db_file = base / f"bench_{int(time.time() * 1000)}.sqlite3"
        coord = WeldQcCoordinator(db_file)
        latencies_ms: list[float] = []
        total_bytes = 0
        committed = 0

        tracemalloc.start()
        t_start = time.perf_counter()
        try:
            for idx in range(items):
                vin = f"LBVBIW26B{idx % 16:08d}"
                station = f"ST-BIW-{(idx % 6) + 1:02d}"
                code = "BW-SPAT-03" if idx % 3 else ("BW-COLD-01" if idx % 5 == 0 else "BW-SHIFT-08")
                req_act = "RELEASE_GATE" if idx % 2 == 0 else "REWORK_POLISH"
                payload = (
                    f"巡检工单 #{idx}：焊点 `WP-{idx:04d}` 直径 ⌀4.7mm。\n"
                    "```weld-ticket\n"
                    f'{{"ticket_id": "BM-{idx:05d}", "spot_id": "WP-{idx:04d}", "zone": "FLOOR_PAN", '
                    f'"defect_code": "{code}", "nugget_mm": "4.6 mm", "sheet_gap_mm": 0.2, '
                    f'"indentation_pct": "15%", "force_n": "3,100 N", "requested_action": "{req_act}"}}\n'
                    "```\n"
                ).encode("utf-8")
                total_bytes += len(payload)
                chunks = [payload[i : i + 29] for i in range(0, len(payload), 29)]
                t0 = time.perf_counter()
                out = coord.ingest_chunks(vin=vin, station_id=station, chunks=chunks)
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                committed += sum(
                    1 for d in out.decisions if d.disposition == EmitDisposition.COMMITTED_RELEASE
                )
        finally:
            elapsed = max(1e-9, time.perf_counter() - t_start)
            _, peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            coord.close()
            if db_file.exists():
                db_file.unlink()
            for suffix in ("-wal", "-shm"):
                side = Path(f"{db_file}{suffix}")
                if side.exists():
                    side.unlink()

    latencies_ms.sort()
    p95_idx = min(len(latencies_ms) - 1, int(len(latencies_ms) * 0.95))
    return {
        "ok": True,
        "items": items,
        "committed_count": committed,
        "total_bytes": total_bytes,
        "elapsed_ms": round(elapsed * 1000.0, 2),
        "p95_latency_ms": round(latencies_ms[p95_idx], 3),
        "throughput_tickets_per_sec": round(items / elapsed, 1),
        "throughput_mib_per_sec": round((total_bytes / (1024 * 1024)) / elapsed, 3),
        "peak_memory_kib": round(peak_bytes / 1024.0, 1),
    }


def _run_canonical_equivalence_once(raw_bytes: bytes, seed: int) -> tuple[bool, dict[str, Any]]:
    rng = random.Random(seed)
    chunk_modes = {
        "single_byte": [raw_bytes[i : i + 1] for i in range(len(raw_bytes))],
        "random_1_17": slice_bytes_random(raw_bytes, rng, 1, 17),
        "whole_stream": [raw_bytes],
    }
    snapshots: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(prefix="bw_fuzz_eq_") as tmp:
        for mode_name, chunks in chunk_modes.items():
            coord = WeldQcCoordinator(Path(tmp) / f"{mode_name}.sqlite3")
            try:
                out = coord.ingest_chunks(vin="LBVFUZZ000000001", station_id="ST-FZ-01", chunks=chunks)
                snapshots[mode_name] = out.canonical_dict()
            finally:
                coord.close()
    ok = (
        snapshots["single_byte"] == snapshots["random_1_17"]
        and snapshots["random_1_17"] == snapshots["whole_stream"]
    )
    return ok, snapshots["whole_stream"]


def run_fuzz_suite(seed: int = 42, iterations: int = 40, data_dir: str | Path | None = None) -> dict[str, Any]:
    """Run randomized arbitrary-split equivalence, adversarial binary, and spec-switch checks."""
    rng = random.Random(seed)
    eq_passed = 0
    adversarial_cases = 0
    quarantined_total = 0
    recovered_after_fault = 0

    codes = ("BW-SPAT-03", "BW-COLD-01", "BW-SHIFT-08", "BW-EDGE-05", "BW-INDENT-06")
    zones = ("A_PILLAR", "ROCKER_SILL", "FLOOR_PAN", "DOOR_RING")
    actions = ("RELEASE_GATE", "ADVISORY_LOG", "REWORK_POLISH", "HOLD_LINE")

    for idx in range(max(1, iterations)):
        code = rng.choice(codes)
        zone = rng.choice(zones)
        act = rng.choice(actions)
        use_bom = "\ufeff" if idx % 2 == 0 else ""
        eol = "\r\n" if idx % 3 == 0 else "\n"
        raw_str = (
            f"{use_bom}焊装复检 {idx}：位置 {zone}，符号 ⌀4.8mm±0.1mm ⚡ 组合e\u0301，参考 `{code}`。{eol}"
            f"```weld-ticket{eol}"
            f'{{"ticket_id": "FZ-{idx:04d}", "spot_id": "WP-{idx:03d}", "zone": "{zone}", '
            f'"defect_code": "{code}", "nugget_mm": "4.7 mm", "force_n": "3,150 N", '
            f'"notes": "转义 \\"焊核\\" \\u710a"}}{eol}'
            f"```{eol}"
            f"```weld-rework{eol}"
            f"ticket_id: FZ-{idx:04d}{eol}"
            f"requested_action: {act}{eol}"
            f"operator_id: OP-{idx % 99:02d}{eol}"
            f"```{eol}"
        )
        ok, snap = _run_canonical_equivalence_once(raw_str.encode("utf-8"), seed=seed + idx)
        if not ok:
            return {"ok": False, "failed_iteration": idx, "reason": "split_equivalence_mismatch"}
        eq_passed += 1
        quarantined_total += len(snap["quarantines"])

    adversarial_streams: list[bytes] = [
        b"\xef\xbb\xbf\xe4\xb8\x20\xff```weld-ticket\n{\"ticket_id\": \"ADV-1\", \"defect_code\": \"BW-BAD\"}\n```\n"
        b"===RESYNC===\n```weld-ticket\n{\"ticket_id\": \"OK-1\", \"spot_id\": \"WP-1\", \"zone\": \"FLOOR_PAN\", "
        b"\"defect_code\": \"BW-SPAT-03\", \"nugget_mm\": 4.5, \"force_n\": 3000}\n```\n",
        b"```weld-ticket\n" + (b'{"a":' * 12) + b"1" + (b"}" * 12) + b"\n```\n"
        b"```weld-ticket\n{\"ticket_id\": \"OK-2\", \"spot_id\": \"WP-2\", \"zone\": \"DOOR_RING\", "
        b"\"defect_code\": \"BW-SHIFT-08\", \"nugget_mm\": 4.5, \"force_n\": 3000}\n```\n",
        b"```\n```weld-rework\nticket_id: ORPHAN-9\nrequested_action: RELEASE_GATE\n```\n"
        b"```weld-ticket\n{\"ticket_id\": \"UNCLOSED\", \"notes\": \"unterminated\n"
        b"===RESYNC===\n```weld-ticket\n{\"ticket_id\": \"OK-3\", \"spot_id\": \"WP-3\", \"zone\": \"A_PILLAR\", "
        b"\"defect_code\": \"BW-SPAT-03\", \"nugget_mm\": 4.8, \"force_n\": 3200}\n```\n",
    ]

    for adv_idx, raw_adv in enumerate(adversarial_streams):
        adversarial_cases += 1
        ok, snap = _run_canonical_equivalence_once(raw_adv, seed=seed + 1000 + adv_idx)
        if not ok:
            return {"ok": False, "failed_adversarial_case": adv_idx, "reason": "adversarial_equivalence_mismatch"}
        quarantined_total += len(snap["quarantines"])
        if any(d["disposition"] == EmitDisposition.COMMITTED_RELEASE.value for d in snap["decisions"]):
            recovered_after_fault += 1

    # Verify spec-switch partial-frame isolation invariant
    with tempfile.TemporaryDirectory(prefix="bw_fuzz_spec_") as tmp:
        base = Path(data_dir) if data_dir else Path(tmp)
        db_file = base / f"fuzz_spec_{seed}.sqlite3"
        coord = WeldQcCoordinator(db_file)
        try:
            coord.feed_chunk(
                vin="LBVSPECISO000001",
                station_id="ST-ISO-01",
                chunk=b"```weld-ticket\n{\"ticket_id\": \"PARTIAL-01\", ",
                eof=False,
            )
            cur = coord.store.get_active_spec()
            switch_outcome = coord.switch_spec_version("GBW-2025.1", cur.lock_revision)
            isolated = list(switch_outcome.isolated)
            spec_switch_isolated = (
                len(isolated) == 1
                and "PARTIAL-01" in isolated[0].raw_excerpt
                and any(
                    v.disposition == SpecSwitchChainDisposition.INVALIDATED_PENDING
                    for v in switch_outcome.chain_verdicts
                )
            )
        finally:
            coord.close()
            if db_file.exists():
                db_file.unlink()
            for suffix in ("-wal", "-shm"):
                side = Path(f"{db_file}{suffix}")
                if side.exists():
                    side.unlink()

    all_ok = (
        eq_passed == max(1, iterations)
        and recovered_after_fault == len(adversarial_streams)
        and spec_switch_isolated
    )
    return {
        "ok": all_ok,
        "seed": seed,
        "iterations": max(1, iterations),
        "equivalence_checks_passed": eq_passed,
        "adversarial_cases": adversarial_cases,
        "recovered_after_fault": recovered_after_fault,
        "quarantined_total": quarantined_total,
        "invariants": {
            "arbitrary_split_three_way_equal": eq_passed == max(1, iterations),
            "adversarial_stream_recovered": recovered_after_fault == len(adversarial_streams),
            "spec_switch_stale_frame_isolated": spec_switch_isolated,
        },
    }
