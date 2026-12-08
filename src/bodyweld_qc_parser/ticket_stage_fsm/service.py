"""Protocol finite state machine for summary, defect item, and rework action stages."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from bodyweld_qc_parser.fence_block_lexer.contracts import LexToken, LexTokenKind

from .contracts import FsmSnapshot, ParsedTicketPayload, StageEvent, StageEventKind, TicketStage

_DEFECT_TAGS = frozenset({"weld-ticket", "weld-defect", "weld-inspect"})
_REWORK_TAGS = frozenset({"weld-rework", "weld-action", "weld-release"})
_ALLOWED_ACTIONS = frozenset(
    {
        "RELEASE_GATE",
        "ADVISORY_LOG",
        "REWORK_POLISH",
        "REWORK_SPOT_ADD",
        "REWORK_TIG",
        "HOLD_LINE",
        "SCRAP_SHELL",
    }
)
_KV_LINE_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*[:=]\s*(.*?)\s*$")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。；;!?！？])\s*")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _strip_inline_comment(value: str) -> str:
    in_quote = False
    quote_ch = ""
    escaped = False
    out: list[str] = []
    for ch in value:
        if escaped:
            out.append(ch)
            escaped = False
            continue
        if in_quote:
            out.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == quote_ch:
                in_quote = False
            continue
        if ch in ('"', "'"):
            in_quote = True
            quote_ch = ch
            out.append(ch)
            continue
        if ch == "#":
            break
        out.append(ch)
    return "".join(out).strip()


def _unquote_kv_value(raw: str) -> str:
    cleaned = _strip_inline_comment(raw)
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        inner = cleaned[1:-1]
        if cleaned[0] == '"':
            return json.loads(cleaned)
        return inner.replace("\\'", "'").replace("\\\\", "\\")
    return cleaned


def parse_structured_block(payload: str) -> tuple[dict[str, Any], str]:
    """Parse either JSON or structured KV welding ticket blocks."""
    stripped = payload.strip()
    if not stripped:
        raise ValueError("Empty structured ticket block")
    if stripped.startswith("{") or stripped.startswith("["):
        loaded = json.loads(stripped)
        if isinstance(loaded, list):
            return {"defects": loaded}, "json"
        if not isinstance(loaded, dict):
            raise ValueError("JSON ticket payload must be an object or array of defect objects")
        return loaded, "json"

    header: dict[str, Any] = {}
    defects: list[dict[str, Any]] = []
    current_defect: dict[str, Any] = {}
    defect_keys = {
        "spot_id",
        "zone",
        "defect_code",
        "nugget_mm",
        "sheet_gap_mm",
        "indentation_pct",
        "force_n",
        "defect_count",
        "notes",
    }

    for raw_line in stripped.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line == "---":
            if current_defect:
                defects.append(current_defect)
                current_defect = {}
            continue
        match = _KV_LINE_RE.match(line)
        if not match:
            raise ValueError(f"Malformed KV line in ticket block: {line!r}")
        key = match.group(1).strip().lower()
        val = _unquote_kv_value(match.group(2))
        if key in defect_keys:
            if key in current_defect and "defect_code" in current_defect:
                defects.append(current_defect)
                current_defect = {}
            current_defect[key] = val
        else:
            header[key] = val

    if current_defect:
        defects.append(current_defect)
    if defects:
        header["defects"] = defects
    return header, "kv"


@dataclass
class _PendingDefectContext:
    ticket_id: str
    vin: str
    station_id: str
    declared_spec_version: str | None
    defects: tuple[dict[str, Any], ...]
    raw_format: str
    nested_fence_count: int
    start_char: int
    end_char: int
    start_byte: int
    end_byte: int
    raw_text: str


class TicketStageFsm:
    """Incremental protocol FSM transitioning across summary, defect, and rework stages."""

    def __init__(self, vin: str, station_id: str) -> None:
        self._vin = vin
        self._station_id = station_id
        self.reset()

    def reset(self) -> None:
        self._stage = TicketStage.SUMMARY_PROSE
        self._seq = 0
        self._pending: _PendingDefectContext | None = None
        self._fault_count = 0
        self._completed = 0

    def snapshot(self) -> FsmSnapshot:
        return FsmSnapshot(
            stage=self._stage,
            seq_no=self._seq,
            has_pending_defect=self._pending is not None,
            pending_ticket_id=self._pending.ticket_id if self._pending else None,
            fault_count=self._fault_count,
            completed_tickets=self._completed,
        )

    @property
    def has_in_flight_state(self) -> bool:
        return self._stage in (
            TicketStage.DEFECT_ITEM_BLOCK,
            TicketStage.REWORK_ACTION_BLOCK,
            TicketStage.AWAITING_ACTION,
        ) or self._pending is not None

    @property
    def pending_ticket_id(self) -> str | None:
        """Ticket id of the received defect segment still awaiting its rework block."""
        return self._pending.ticket_id if self._pending is not None else None

    def pending_defect_excerpt(self) -> str:
        """Original raw text of the uncommitted defect segment awaiting rework action.

        Used when a process-spec switch invalidates the pending chain so the
        original weld-spot measurements are preserved instead of a placeholder.
        """
        return self._pending.raw_text if self._pending is not None else ""

    def feed_tokens(self, tokens: list[LexToken]) -> list[StageEvent]:
        events: list[StageEvent] = []
        for token in tokens:
            self._process_token(token, events)
        return events

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _emit_fault(
        self,
        out: list[StageEvent],
        token: LexToken,
        fault_code: str,
        detail: str,
        enter_resync: bool = False,
    ) -> None:
        self._fault_count += 1
        if enter_resync:
            self._stage = TicketStage.RESYNC_SEEK
        else:
            self._stage = TicketStage.AWAITING_ACTION if self._pending else TicketStage.SUMMARY_PROSE
        out.append(
            StageEvent(
                seq_no=self._next_seq(),
                kind=StageEventKind.STAGE_FAULT,
                stage=self._stage,
                start_char=token.start_char,
                end_char=token.end_char,
                start_byte=token.start_byte,
                end_byte=token.end_byte,
                payload_sha256=_sha256_text(f"{fault_code}:{token.text}"),
                text=token.text[:256],
                fault_code=fault_code,
                fault_detail=detail,
            )
        )

    def _flush_pending_standalone(self, out: list[StageEvent]) -> None:
        if self._pending is None:
            return
        ctx = self._pending
        self._pending = None
        self._completed += 1
        payload = ParsedTicketPayload(
            ticket_id=ctx.ticket_id,
            vin=ctx.vin,
            station_id=ctx.station_id,
            declared_spec_version=ctx.declared_spec_version,
            defects=ctx.defects,
            requested_action=None,
            raw_format=ctx.raw_format,
            nested_fence_count=ctx.nested_fence_count,
        )
        canonical = json.dumps(payload.to_dict(), ensure_ascii=False, sort_keys=True)
        out.append(
            StageEvent(
                seq_no=self._next_seq(),
                kind=StageEventKind.TICKET_READY,
                stage=TicketStage.SUMMARY_PROSE,
                start_char=ctx.start_char,
                end_char=ctx.end_char,
                start_byte=ctx.start_byte,
                end_byte=ctx.end_byte,
                payload_sha256=_sha256_text(canonical),
                text=ctx.raw_text,
                ticket=payload,
            )
        )

    def _process_token(self, token: LexToken, out: list[StageEvent]) -> None:
        kind = token.kind

        if kind == LexTokenKind.RESYNC_MARKER:
            self._pending = None
            self._stage = TicketStage.SUMMARY_PROSE
            out.append(
                StageEvent(
                    seq_no=self._next_seq(),
                    kind=StageEventKind.RESYNC_RECOVERED,
                    stage=TicketStage.SUMMARY_PROSE,
                    start_char=token.start_char,
                    end_char=token.end_char,
                    start_byte=token.start_byte,
                    end_byte=token.end_byte,
                    payload_sha256=_sha256_text(token.text),
                    text=token.text,
                )
            )
            return

        if kind == LexTokenKind.STREAM_EOF:
            self._flush_pending_standalone(out)
            self._stage = TicketStage.SUMMARY_PROSE
            return

        if kind == LexTokenKind.LINE_OVERFLOW:
            self._emit_fault(out, token, "LINE_LENGTH_OVERFLOW", "Prose or payload line exceeded length cap", True)
            return

        if kind == LexTokenKind.STRAY_FENCE_CLOSE:
            self._emit_fault(
                out,
                token,
                "ILLEGAL_STRAY_CLOSE",
                "Encountered closing fence delimiter without an active open block",
                False,
            )
            return

        if kind == LexTokenKind.PROSE_LINE:
            if self._stage == TicketStage.RESYNC_SEEK:
                # Ignore stray noise until a clean fence or resync marker appears
                return
            self._emit_prose_notes(token, out)
            return

        if kind == LexTokenKind.FENCE_OPEN:
            tag = token.info_tag.lower()
            if tag in _DEFECT_TAGS:
                self._stage = TicketStage.DEFECT_ITEM_BLOCK
            elif tag in _REWORK_TAGS:
                self._stage = TicketStage.REWORK_ACTION_BLOCK
            else:
                self._stage = TicketStage.RESYNC_SEEK
            return

        if kind == LexTokenKind.FENCE_CLOSE:
            if self._stage in (TicketStage.DEFECT_ITEM_BLOCK, TicketStage.REWORK_ACTION_BLOCK):
                self._stage = TicketStage.AWAITING_ACTION if self._pending else TicketStage.SUMMARY_PROSE
            return

        if kind == LexTokenKind.FENCE_BLOCK:
            self._handle_fence_block(token, out)

    def _emit_prose_notes(self, token: LexToken, out: list[StageEvent]) -> None:
        stripped = token.text.strip()
        if not stripped:
            return
        segments = [seg.strip() for seg in _SENTENCE_SPLIT_RE.split(stripped) if seg.strip()]
        cursor = token.start_char
        inline_list = tuple(span.content for span in token.inline_codes)
        for seg in segments:
            pos = token.text.find(seg, max(0, cursor - token.start_char))
            seg_start = token.start_char + (pos if pos >= 0 else 0)
            seg_end = seg_start + len(seg)
            cursor = seg_end
            out.append(
                StageEvent(
                    seq_no=self._next_seq(),
                    kind=StageEventKind.SUMMARY_NOTE,
                    stage=TicketStage.SUMMARY_PROSE,
                    start_char=seg_start,
                    end_char=seg_end,
                    start_byte=token.start_byte,
                    end_byte=token.end_byte,
                    payload_sha256=_sha256_text(seg),
                    text=seg,
                    inline_codes=inline_list,
                )
            )

    def _handle_fence_block(self, token: LexToken, out: list[StageEvent]) -> None:
        tag = token.info_tag.lower()
        diag = token.diagnostics
        if diag is not None and diag.has_fault():
            fault_code = self._classify_diag_fault(diag)
            detail = diag.truncated_reason or fault_code
            self._emit_fault(out, token, fault_code, detail, enter_resync=False)
            return

        if tag not in _DEFECT_TAGS and tag not in _REWORK_TAGS:
            self._emit_fault(
                out,
                token,
                "UNKNOWN_FENCE_TAG",
                f"Unsupported fenced block info tag: {tag!r}",
                enter_resync=False,
            )
            return

        try:
            data, fmt = parse_structured_block(token.text)
        except (ValueError, json.JSONDecodeError) as exc:
            code = "MALFORMED_JSON" if token.text.lstrip().startswith(("{", "[")) else "MALFORMED_KV"
            self._emit_fault(out, token, code, str(exc), enter_resync=False)
            return

        if tag in _DEFECT_TAGS:
            self._handle_defect_payload(token, data, fmt, out)
        else:
            self._handle_rework_payload(token, data, fmt, out)

    def _handle_defect_payload(
        self,
        token: LexToken,
        data: dict[str, Any],
        fmt: str,
        out: list[StageEvent],
    ) -> None:
        raw_defects = data.get("defects")
        if raw_defects is None and ("defect_code" in data or "spot_id" in data):
            raw_defects = [data]
        if not isinstance(raw_defects, list) or not all(isinstance(x, dict) for x in raw_defects):
            self._emit_fault(
                out,
                token,
                "INVALID_DEFECT_STRUCTURE",
                "Defect ticket block must contain a list of defect entries or defect_code fields",
                enter_resync=False,
            )
            return

        ticket_id = str(data.get("ticket_id") or f"TKT-{self._vin[-6:]}-{self._seq + 1:04d}").strip()
        vin = str(data.get("vin") or self._vin).strip()
        station_id = str(data.get("station_id") or self._station_id).strip()
        declared_spec = str(data["spec_version"]).strip() if data.get("spec_version") else None
        requested_action = str(data["requested_action"]).strip().upper() if data.get("requested_action") else None
        if requested_action and requested_action not in _ALLOWED_ACTIONS:
            self._emit_fault(
                out,
                token,
                "UNKNOWN_REWORK_ACTION",
                f"Unsupported requested_action: {requested_action!r}",
                enter_resync=False,
            )
            return

        if self._pending is not None and self._pending.ticket_id != ticket_id:
            self._flush_pending_standalone(out)

        nested_cnt = token.diagnostics.nested_fence_count if token.diagnostics else 0
        if requested_action is not None:
            self._completed += 1
            self._pending = None
            self._stage = TicketStage.SUMMARY_PROSE
            payload = ParsedTicketPayload(
                ticket_id=ticket_id,
                vin=vin,
                station_id=station_id,
                declared_spec_version=declared_spec,
                defects=tuple(dict(item) for item in raw_defects),
                requested_action=requested_action,
                operator_id=str(data.get("operator_id") or "").strip(),
                idempotency_key=str(data["idempotency_key"]).strip() if data.get("idempotency_key") else None,
                reason=str(data.get("reason") or "").strip(),
                raw_format=fmt,
                nested_fence_count=nested_cnt,
            )
            canonical = json.dumps(payload.to_dict(), ensure_ascii=False, sort_keys=True)
            out.append(
                StageEvent(
                    seq_no=self._next_seq(),
                    kind=StageEventKind.TICKET_READY,
                    stage=TicketStage.SUMMARY_PROSE,
                    start_char=token.start_char,
                    end_char=token.end_char,
                    start_byte=token.start_byte,
                    end_byte=token.end_byte,
                    payload_sha256=_sha256_text(canonical),
                    text=token.text,
                    ticket=payload,
                )
            )
            return

        self._pending = _PendingDefectContext(
            ticket_id=ticket_id,
            vin=vin,
            station_id=station_id,
            declared_spec_version=declared_spec,
            defects=tuple(dict(item) for item in raw_defects),
            raw_format=fmt,
            nested_fence_count=nested_cnt,
            start_char=token.start_char,
            end_char=token.end_char,
            start_byte=token.start_byte,
            end_byte=token.end_byte,
            raw_text=token.text,
        )
        self._stage = TicketStage.AWAITING_ACTION

    def _handle_rework_payload(
        self,
        token: LexToken,
        data: dict[str, Any],
        fmt: str,
        out: list[StageEvent],
    ) -> None:
        action = str(data.get("requested_action") or data.get("action") or "").strip().upper()
        if action not in _ALLOWED_ACTIONS:
            self._emit_fault(
                out,
                token,
                "UNKNOWN_REWORK_ACTION",
                f"Rework block missing or invalid action: {action!r}",
                enter_resync=False,
            )
            return

        req_ticket_id = str(data.get("ticket_id") or "").strip()
        inline_defects = data.get("defects")
        no_defects_flag = str(data.get("no_defects") or "").strip().lower() in ("true", "1", "yes")

        if self._pending is not None and (not req_ticket_id or req_ticket_id == self._pending.ticket_id):
            ctx = self._pending
            self._pending = None
            merged_defects = ctx.defects
            if isinstance(inline_defects, list) and all(isinstance(x, dict) for x in inline_defects):
                merged_defects = ctx.defects + tuple(dict(x) for x in inline_defects)
            declared_spec = str(data["spec_version"]).strip() if data.get("spec_version") else ctx.declared_spec_version
            payload = ParsedTicketPayload(
                ticket_id=ctx.ticket_id,
                vin=ctx.vin,
                station_id=ctx.station_id,
                declared_spec_version=declared_spec,
                defects=merged_defects,
                requested_action=action,
                operator_id=str(data.get("operator_id") or "").strip(),
                idempotency_key=str(data["idempotency_key"]).strip() if data.get("idempotency_key") else None,
                reason=str(data.get("reason") or "").strip(),
                raw_format=f"{ctx.raw_format}+{fmt}",
                nested_fence_count=ctx.nested_fence_count,
            )
            start_char, start_byte = ctx.start_char, ctx.start_byte
        elif isinstance(inline_defects, list) or no_defects_flag:
            if inline_defects is not None and not all(isinstance(x, dict) for x in inline_defects):
                self._emit_fault(out, token, "INVALID_DEFECT_STRUCTURE", "Inline defects must be objects")
                return
            payload = ParsedTicketPayload(
                ticket_id=req_ticket_id or f"RWK-{self._vin[-6:]}-{self._seq + 1:04d}",
                vin=str(data.get("vin") or self._vin).strip(),
                station_id=str(data.get("station_id") or self._station_id).strip(),
                declared_spec_version=str(data["spec_version"]).strip() if data.get("spec_version") else None,
                defects=tuple(dict(x) for x in (inline_defects or [])),
                requested_action=action,
                operator_id=str(data.get("operator_id") or "").strip(),
                idempotency_key=str(data["idempotency_key"]).strip() if data.get("idempotency_key") else None,
                reason=str(data.get("reason") or "").strip(),
                raw_format=fmt,
            )
            start_char, start_byte = token.start_char, token.start_byte
        else:
            self._emit_fault(
                out,
                token,
                "ORPHAN_REWORK_ACTION",
                f"Rework action for {req_ticket_id or '<unspecified>'} arrived without a preceding defect ticket",
                enter_resync=False,
            )
            return

        self._completed += 1
        self._stage = TicketStage.SUMMARY_PROSE
        canonical = json.dumps(payload.to_dict(), ensure_ascii=False, sort_keys=True)
        out.append(
            StageEvent(
                seq_no=self._next_seq(),
                kind=StageEventKind.TICKET_READY,
                stage=TicketStage.SUMMARY_PROSE,
                start_char=start_char,
                end_char=token.end_char,
                start_byte=start_byte,
                end_byte=token.end_byte,
                payload_sha256=_sha256_text(canonical),
                text=token.text,
                ticket=payload,
            )
        )

    @staticmethod
    def _classify_diag_fault(diag: Any) -> str:
        if diag.overflowed:
            return "PAYLOAD_OVERFLOW"
        if diag.depth_exceeded:
            return "NESTING_DEPTH_EXCEEDED"
        if diag.unclosed:
            return "UNCLOSED_FENCE"
        if diag.quote_error:
            return "UNCLOSED_QUOTE"
        if diag.escape_error:
            return "INVALID_ESCAPE_SEQUENCE"
        return "LEXER_DIAGNOSTIC_FAULT"
