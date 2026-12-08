"""Bounded per-VIN stream buffer with amortized O(1) compaction and spec-epoch isolation."""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass, field

from bodyweld_qc_parser.weld_session_store.contracts import ProcessSpecProfile

from .contracts import (
    BackpressureOverflowError,
    BackpressureState,
    BufferPushResult,
    BufferQuotaConfig,
    StaleFrameDrop,
    VinBufferTelemetry,
)


@dataclass
class _VinSlot:
    vin: str
    station_id: str
    spec_version: str
    spec_lock_revision: int
    buf: bytearray = field(default_factory=bytearray)
    head: int = 0
    total_received: int = 0
    total_drained: int = 0
    compaction_count: int = 0
    in_flight_frame: bool = False
    eof_marked: bool = False

    @property
    def pending_bytes(self) -> int:
        return len(self.buf) - self.head


class StationFeedBuffer:
    """Manages isolated bounded byte buffers per VIN with backpressure and epoch eviction."""

    def __init__(
        self,
        active_spec: ProcessSpecProfile,
        quota: BufferQuotaConfig | None = None,
    ) -> None:
        self._quota = quota or BufferQuotaConfig()
        self._active_spec_version = active_spec.spec_version
        self._active_lock_revision = active_spec.lock_revision
        self._slots: OrderedDict[str, _VinSlot] = OrderedDict()
        self._global_pending_bytes = 0
        self._lock = threading.RLock()

    @property
    def quota(self) -> BufferQuotaConfig:
        return self._quota

    @property
    def active_spec_version(self) -> str:
        with self._lock:
            return self._active_spec_version

    @property
    def active_lock_revision(self) -> int:
        with self._lock:
            return self._active_lock_revision

    @property
    def global_pending_bytes(self) -> int:
        with self._lock:
            return self._global_pending_bytes

    def bind_vin(self, vin: str, station_id: str) -> VinBufferTelemetry:
        with self._lock:
            slot = self._slots.get(vin)
            if slot is None:
                slot = _VinSlot(
                    vin=vin,
                    station_id=station_id,
                    spec_version=self._active_spec_version,
                    spec_lock_revision=self._active_lock_revision,
                )
                self._slots[vin] = slot
            else:
                slot.station_id = station_id
                self._slots.move_to_end(vin)
            return self._telemetry_for(slot)

    def set_in_flight(self, vin: str, in_flight: bool) -> None:
        with self._lock:
            slot = self._slots.get(vin)
            if slot is not None:
                slot.in_flight_frame = in_flight

    def push(self, vin: str, station_id: str, chunk: bytes | bytearray | memoryview) -> BufferPushResult:
        raw = bytes(chunk)
        with self._lock:
            slot = self._slots.get(vin)
            if slot is None:
                slot = _VinSlot(
                    vin=vin,
                    station_id=station_id,
                    spec_version=self._active_spec_version,
                    spec_lock_revision=self._active_lock_revision,
                )
                self._slots[vin] = slot
            else:
                slot.station_id = station_id
                slot.eof_marked = False
                self._slots.move_to_end(vin)

            incoming_len = len(raw)
            if slot.pending_bytes + incoming_len > self._quota.per_vin_max_bytes:
                raise BackpressureOverflowError(
                    vin=vin,
                    buffered_bytes=slot.pending_bytes,
                    incoming_bytes=incoming_len,
                    max_bytes=self._quota.per_vin_max_bytes,
                )

            evicted = self._enforce_global_quota(exclude_vin=vin, needed_bytes=incoming_len)
            if self._global_pending_bytes + incoming_len > self._quota.global_max_bytes:
                raise BackpressureOverflowError(
                    vin=vin,
                    buffered_bytes=self._global_pending_bytes,
                    incoming_bytes=incoming_len,
                    max_bytes=self._quota.global_max_bytes,
                )

            if incoming_len > 0:
                slot.buf.extend(raw)
                slot.total_received += incoming_len
                self._global_pending_bytes += incoming_len

            state = self._classify_pressure(slot.pending_bytes)
            return BufferPushResult(
                vin=vin,
                station_id=slot.station_id,
                accepted_bytes=incoming_len,
                pending_bytes=slot.pending_bytes,
                backpressure=state,
                spec_version=slot.spec_version,
                spec_lock_revision=slot.spec_lock_revision,
                evicted_vins=tuple(evicted),
            )

    def drain(self, vin: str, max_bytes: int | None = None) -> bytes:
        with self._lock:
            slot = self._slots.get(vin)
            if slot is None or slot.pending_bytes == 0:
                return b""
            available = slot.pending_bytes
            take = available if max_bytes is None else min(available, max(0, max_bytes))
            if take == 0:
                return b""
            out = bytes(slot.buf[slot.head : slot.head + take])
            slot.head += take
            slot.total_drained += take
            self._global_pending_bytes -= take
            self._maybe_compact(slot)
            return out

    def peek(self, vin: str, max_bytes: int = 128) -> bytes:
        with self._lock:
            slot = self._slots.get(vin)
            if slot is None or slot.pending_bytes == 0:
                return b""
            take = min(slot.pending_bytes, max(0, max_bytes))
            return bytes(slot.buf[slot.head : slot.head + take])

    def mark_eof(self, vin: str) -> None:
        with self._lock:
            slot = self._slots.get(vin)
            if slot is not None:
                slot.eof_marked = True

    def on_spec_version_changed(self, new_spec: ProcessSpecProfile) -> list[StaleFrameDrop]:
        """Propagate process spec switch: isolate unread partial buffers from prior epochs."""
        drops: list[StaleFrameDrop] = []
        with self._lock:
            self._active_spec_version = new_spec.spec_version
            self._active_lock_revision = new_spec.lock_revision
            for slot in self._slots.values():
                if (
                    slot.spec_version == new_spec.spec_version
                    and slot.spec_lock_revision == new_spec.lock_revision
                ):
                    continue
                pending_snapshot = bytes(slot.buf[slot.head :]) if slot.pending_bytes > 0 else b""
                if pending_snapshot or slot.in_flight_frame:
                    drops.append(
                        StaleFrameDrop(
                            vin=slot.vin,
                            station_id=slot.station_id,
                            stale_spec_version=slot.spec_version,
                            stale_lock_revision=slot.spec_lock_revision,
                            new_spec_version=new_spec.spec_version,
                            new_lock_revision=new_spec.lock_revision,
                            dropped_bytes=pending_snapshot,
                            had_in_flight_frame=slot.in_flight_frame,
                        )
                    )
                    self._global_pending_bytes -= len(pending_snapshot)
                    slot.buf.clear()
                    slot.head = 0
                    slot.in_flight_frame = False
                slot.spec_version = new_spec.spec_version
                slot.spec_lock_revision = new_spec.lock_revision
        return drops

    def remove_vin(self, vin: str) -> bool:
        with self._lock:
            slot = self._slots.pop(vin, None)
            if slot is None:
                return False
            self._global_pending_bytes -= slot.pending_bytes
            return True

    def get_telemetry(self, vin: str) -> VinBufferTelemetry | None:
        with self._lock:
            slot = self._slots.get(vin)
            return self._telemetry_for(slot) if slot is not None else None

    def list_telemetry(self) -> list[VinBufferTelemetry]:
        with self._lock:
            return [self._telemetry_for(slot) for slot in self._slots.values()]

    def _maybe_compact(self, slot: _VinSlot) -> None:
        if slot.head == len(slot.buf):
            if len(slot.buf) > 0:
                slot.buf.clear()
                slot.head = 0
                slot.compaction_count += 1
            return
        if slot.head >= self._quota.compact_threshold_bytes and slot.head * 2 >= len(slot.buf):
            del slot.buf[: slot.head]
            slot.head = 0
            slot.compaction_count += 1

    def _enforce_global_quota(self, exclude_vin: str, needed_bytes: int) -> list[str]:
        evicted: list[str] = []
        if self._global_pending_bytes + needed_bytes <= self._quota.global_max_bytes:
            return evicted
        candidates = [
            vin
            for vin, slot in self._slots.items()
            if vin != exclude_vin and not slot.in_flight_frame
        ]
        for vin in candidates:
            if self._global_pending_bytes + needed_bytes <= self._quota.global_max_bytes:
                break
            slot = self._slots.pop(vin)
            self._global_pending_bytes -= slot.pending_bytes
            evicted.append(vin)
        return evicted

    def _classify_pressure(self, pending: int) -> BackpressureState:
        if pending >= self._quota.per_vin_max_bytes:
            return BackpressureState.OVERFLOW
        if pending >= self._quota.high_watermark_bytes():
            return BackpressureState.HIGH_WATERMARK
        return BackpressureState.NORMAL

    def _telemetry_for(self, slot: _VinSlot) -> VinBufferTelemetry:
        return VinBufferTelemetry(
            vin=slot.vin,
            station_id=slot.station_id,
            spec_version=slot.spec_version,
            spec_lock_revision=slot.spec_lock_revision,
            pending_bytes=slot.pending_bytes,
            backing_capacity_bytes=len(slot.buf),
            total_received_bytes=slot.total_received,
            total_drained_bytes=slot.total_drained,
            compaction_count=slot.compaction_count,
            in_flight_frame=slot.in_flight_frame,
            backpressure=self._classify_pressure(slot.pending_bytes),
        )
