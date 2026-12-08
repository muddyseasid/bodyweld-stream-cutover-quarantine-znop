"""Contracts for VIN station feed buffering, backpressure, and spec epoch tracking."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class BackpressureState(str, Enum):
    """Buffer occupancy health levels for a VIN stream."""

    NORMAL = "NORMAL"
    HIGH_WATERMARK = "HIGH_WATERMARK"
    OVERFLOW = "OVERFLOW"


class FeedBufferError(Exception):
    """Base error raised by the station feed buffer."""


class BackpressureOverflowError(FeedBufferError):
    """Raised when incoming bytes exceed the configured per-VIN buffer quota."""

    def __init__(self, vin: str, buffered_bytes: int, incoming_bytes: int, max_bytes: int) -> None:
        self.vin = vin
        self.buffered_bytes = buffered_bytes
        self.incoming_bytes = incoming_bytes
        self.max_bytes = max_bytes
        super().__init__(
            f"VIN {vin} buffer overflow: pending={buffered_bytes}, incoming={incoming_bytes}, limit={max_bytes}"
        )


@dataclass(frozen=True)
class BufferQuotaConfig:
    """Memory bounds and compaction thresholds for station stream buffers."""

    per_vin_max_bytes: int = 65536
    high_watermark_ratio: float = 0.8
    global_max_bytes: int = 1048576
    compact_threshold_bytes: int = 4096

    def high_watermark_bytes(self) -> int:
        return max(1, int(self.per_vin_max_bytes * self.high_watermark_ratio))

    def to_dict(self) -> dict[str, Any]:
        return {
            "per_vin_max_bytes": self.per_vin_max_bytes,
            "high_watermark_ratio": self.high_watermark_ratio,
            "global_max_bytes": self.global_max_bytes,
            "compact_threshold_bytes": self.compact_threshold_bytes,
        }


@dataclass(frozen=True)
class BufferPushResult:
    """Result metadata returned after pushing a byte chunk into a VIN buffer."""

    vin: str
    station_id: str
    accepted_bytes: int
    pending_bytes: int
    backpressure: BackpressureState
    spec_version: str
    spec_lock_revision: int
    evicted_vins: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "vin": self.vin,
            "station_id": self.station_id,
            "accepted_bytes": self.accepted_bytes,
            "pending_bytes": self.pending_bytes,
            "backpressure": self.backpressure.value,
            "spec_version": self.spec_version,
            "spec_lock_revision": self.spec_lock_revision,
            "evicted_vins": list(self.evicted_vins),
        }


@dataclass(frozen=True)
class StaleFrameDrop:
    """Uncommitted partial frame discarded when the active welding spec changed."""

    vin: str
    station_id: str
    stale_spec_version: str
    stale_lock_revision: int
    new_spec_version: str
    new_lock_revision: int
    dropped_bytes: bytes
    had_in_flight_frame: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "vin": self.vin,
            "station_id": self.station_id,
            "stale_spec_version": self.stale_spec_version,
            "stale_lock_revision": self.stale_lock_revision,
            "new_spec_version": self.new_spec_version,
            "new_lock_revision": self.new_lock_revision,
            "dropped_byte_count": len(self.dropped_bytes),
            "had_in_flight_frame": self.had_in_flight_frame,
        }


@dataclass(frozen=True)
class VinBufferTelemetry:
    """Point-in-time metrics for a single VIN stream buffer."""

    vin: str
    station_id: str
    spec_version: str
    spec_lock_revision: int
    pending_bytes: int
    backing_capacity_bytes: int
    total_received_bytes: int
    total_drained_bytes: int
    compaction_count: int
    in_flight_frame: bool
    backpressure: BackpressureState

    def to_dict(self) -> dict[str, Any]:
        return {
            "vin": self.vin,
            "station_id": self.station_id,
            "spec_version": self.spec_version,
            "spec_lock_revision": self.spec_lock_revision,
            "pending_bytes": self.pending_bytes,
            "backing_capacity_bytes": self.backing_capacity_bytes,
            "total_received_bytes": self.total_received_bytes,
            "total_drained_bytes": self.total_drained_bytes,
            "compaction_count": self.compaction_count,
            "in_flight_frame": self.in_flight_frame,
            "backpressure": self.backpressure.value,
        }
