"""Contracts for the welding ticket multi-stage protocol finite state machine."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class TicketStage(str, Enum):
    """Protocol states of a VIN quality-control ticket stream."""

    SUMMARY_PROSE = "SUMMARY_PROSE"
    DEFECT_ITEM_BLOCK = "DEFECT_ITEM_BLOCK"
    AWAITING_ACTION = "AWAITING_ACTION"
    REWORK_ACTION_BLOCK = "REWORK_ACTION_BLOCK"
    RESYNC_SEEK = "RESYNC_SEEK"


class StageEventKind(str, Enum):
    """Deterministic events produced by TicketStageFsm."""

    SUMMARY_NOTE = "SUMMARY_NOTE"
    TICKET_READY = "TICKET_READY"
    STAGE_FAULT = "STAGE_FAULT"
    RESYNC_RECOVERED = "RESYNC_RECOVERED"


@dataclass(frozen=True)
class ParsedTicketPayload:
    """Structured defect and rework payload assembled by the ticket FSM."""

    ticket_id: str
    vin: str
    station_id: str
    declared_spec_version: str | None
    defects: tuple[dict[str, Any], ...]
    requested_action: str | None = None
    operator_id: str = ""
    idempotency_key: str | None = None
    reason: str = ""
    raw_format: str = "json"
    nested_fence_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "vin": self.vin,
            "station_id": self.station_id,
            "declared_spec_version": self.declared_spec_version,
            "defects": [dict(item) for item in self.defects],
            "requested_action": self.requested_action,
            "operator_id": self.operator_id,
            "idempotency_key": self.idempotency_key,
            "reason": self.reason,
            "raw_format": self.raw_format,
            "nested_fence_count": self.nested_fence_count,
        }


@dataclass(frozen=True)
class StageEvent:
    """Canonical event emitted on valid stage completion or protocol fault."""

    seq_no: int
    kind: StageEventKind
    stage: TicketStage
    start_char: int
    end_char: int
    start_byte: int
    end_byte: int
    payload_sha256: str
    text: str = ""
    inline_codes: tuple[str, ...] = field(default_factory=tuple)
    ticket: ParsedTicketPayload | None = None
    fault_code: str = ""
    fault_detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "kind": self.kind.value,
            "stage": self.stage.value,
            "start_char": self.start_char,
            "end_char": self.end_char,
            "start_byte": self.start_byte,
            "end_byte": self.end_byte,
            "payload_sha256": self.payload_sha256,
            "text": self.text,
            "inline_codes": list(self.inline_codes),
            "ticket": self.ticket.to_dict() if self.ticket else None,
            "fault_code": self.fault_code,
            "fault_detail": self.fault_detail,
        }


@dataclass(frozen=True)
class FsmSnapshot:
    """Diagnostic state snapshot of a VIN TicketStageFsm instance."""

    stage: TicketStage
    seq_no: int
    has_pending_defect: bool
    pending_ticket_id: str | None
    fault_count: int
    completed_tickets: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage.value,
            "seq_no": self.seq_no,
            "has_pending_defect": self.has_pending_defect,
            "pending_ticket_id": self.pending_ticket_id,
            "fault_count": self.fault_count,
            "completed_tickets": self.completed_tickets,
        }
