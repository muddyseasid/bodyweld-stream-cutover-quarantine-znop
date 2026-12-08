"""Incremental UTF-8 byte stitcher with split BOM, CRLF, and grapheme offset tracking."""

from __future__ import annotations

import unicodedata

from .contracts import CharPosition, DecodeAnomaly, DecodeAnomalyKind, StitcherSnapshot, StitchedTextSpan

_UTF8_BOM = b"\xef\xbb\xbf"
_ZWJ = "\u200d"
_VARIATION_SELECTORS = range(0xFE00, 0xFE10)


def _expected_utf8_len(lead_byte: int) -> int:
    if lead_byte < 0x80:
        return 1
    if 0xC2 <= lead_byte <= 0xDF:
        return 2
    if 0xE0 <= lead_byte <= 0xEF:
        return 3
    if 0xF0 <= lead_byte <= 0xF4:
        return 4
    return 0


def _is_valid_continuation(seq: bytearray) -> bool:
    n = len(seq)
    if n == 1:
        return seq[0] < 0x80
    b0, b1 = seq[0], seq[1]
    if b0 == 0xE0:
        if not (0xA0 <= b1 <= 0xBF):
            return False
    elif b0 == 0xED:
        if not (0x80 <= b1 <= 0x9F):
            return False
    elif b0 == 0xF0:
        if not (0x90 <= b1 <= 0xBF):
            return False
    elif b0 == 0xF4:
        if not (0x80 <= b1 <= 0x8F):
            return False
    else:
        if not (0x80 <= b1 <= 0xBF):
            return False
    for idx in range(2, n):
        if not (0x80 <= seq[idx] <= 0xBF):
            return False
    return True


class Utf8SpanStitcher:
    """Byte-by-byte UTF-8 stitcher guaranteeing identical offsets under arbitrary chunk splits."""

    def __init__(self, strip_bom: bool = True, normalize_crlf: bool = True) -> None:
        self._strip_bom = strip_bom
        self._normalize_crlf = normalize_crlf
        self._bom_phase = strip_bom
        self._bom_buf = bytearray()
        self._pending = bytearray()
        self._pending_start_byte = 0
        self._pending_cr_start: int | None = None
        self._raw_byte_cursor = 0
        self._char_cursor = 0
        self._grapheme_cursor = 0
        self._prev_was_zwj = False
        self._bom_was_stripped = False
        self._total_anomalies = 0

    def reset(self) -> None:
        self._bom_phase = self._strip_bom
        self._bom_buf.clear()
        self._pending.clear()
        self._pending_start_byte = 0
        self._pending_cr_start = None
        self._raw_byte_cursor = 0
        self._char_cursor = 0
        self._grapheme_cursor = 0
        self._prev_was_zwj = False
        self._bom_was_stripped = False
        self._total_anomalies = 0

    def snapshot(self) -> StitcherSnapshot:
        return StitcherSnapshot(
            bytes_consumed=self._raw_byte_cursor,
            chars_emitted=self._char_cursor,
            graphemes_emitted=self._grapheme_cursor,
            pending_byte_count=len(self._pending) + len(self._bom_buf) + (1 if self._pending_cr_start is not None else 0),
            bom_stripped=self._bom_was_stripped,
            anomaly_count=self._total_anomalies,
        )

    def _advances_grapheme(self, ch: str) -> bool:
        code = ord(ch)
        if ch == _ZWJ:
            self._prev_was_zwj = True
            return False
        if self._prev_was_zwj:
            self._prev_was_zwj = False
            return False
        if unicodedata.combining(ch) != 0:
            return False
        if code in _VARIATION_SELECTORS:
            return False
        cat = unicodedata.category(ch)
        if cat in ("Mn", "Me"):
            return False
        return True

    def _emit_char(
        self,
        ch: str,
        byte_start: int,
        byte_end: int,
        out_chars: list[str],
        out_positions: list[CharPosition],
    ) -> None:
        if self._normalize_crlf:
            if self._pending_cr_start is not None:
                if ch == "\n":
                    cr_start = self._pending_cr_start
                    self._pending_cr_start = None
                    self._append_final_char("\n", cr_start, byte_end, out_chars, out_positions)
                    return
                cr_start = self._pending_cr_start
                self._pending_cr_start = None
                self._append_final_char("\n", cr_start, cr_start + 1, out_chars, out_positions)
            if ch == "\r":
                self._pending_cr_start = byte_start
                return
        self._append_final_char(ch, byte_start, byte_end, out_chars, out_positions)

    def _append_final_char(
        self,
        ch: str,
        byte_start: int,
        byte_end: int,
        out_chars: list[str],
        out_positions: list[CharPosition],
    ) -> None:
        char_pos = self._char_cursor
        if self._advances_grapheme(ch):
            grapheme_pos = self._grapheme_cursor
            self._grapheme_cursor += 1
        else:
            grapheme_pos = max(0, self._grapheme_cursor - 1)
        self._char_cursor += 1
        out_chars.append(ch)
        out_positions.append(
            CharPosition(
                char=ch,
                char_offset=char_pos,
                grapheme_offset=grapheme_pos,
                byte_start=byte_start,
                byte_end=byte_end,
            )
        )

    def _consume_byte(
        self,
        byte_val: int,
        byte_offset: int,
        out_chars: list[str],
        out_positions: list[CharPosition],
        anomalies: list[DecodeAnomaly],
    ) -> None:
        if not self._pending:
            expected = _expected_utf8_len(byte_val)
            if expected == 1:
                self._emit_char(chr(byte_val), byte_offset, byte_offset + 1, out_chars, out_positions)
                return
            if expected == 0:
                kind = (
                    DecodeAnomalyKind.OVERLONG_OR_SURROGATE
                    if byte_val in (0xC0, 0xC1) or byte_val >= 0xF5
                    else DecodeAnomalyKind.INVALID_UTF8_SEQUENCE
                )
                self._record_anomaly(kind, byte_offset, bytes([byte_val]), out_chars, out_positions, anomalies)
                return
            self._pending.append(byte_val)
            self._pending_start_byte = byte_offset
            return

        self._pending.append(byte_val)
        expected = _expected_utf8_len(self._pending[0])
        if not _is_valid_continuation(self._pending):
            bad_prefix = bytes(self._pending[:-1])
            bad_start = self._pending_start_byte
            self._pending.clear()
            kind = (
                DecodeAnomalyKind.OVERLONG_OR_SURROGATE
                if bad_prefix and bad_prefix[0] in (0xE0, 0xED, 0xF0, 0xF4)
                else DecodeAnomalyKind.INVALID_UTF8_SEQUENCE
            )
            self._record_anomaly(kind, bad_start, bad_prefix, out_chars, out_positions, anomalies)
            # Re-evaluate the current byte cleanly as a fresh start byte
            self._consume_byte(byte_val, byte_offset, out_chars, out_positions, anomalies)
            return

        if len(self._pending) == expected:
            seq = bytes(self._pending)
            seq_start = self._pending_start_byte
            self._pending.clear()
            try:
                decoded = seq.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                self._record_anomaly(
                    DecodeAnomalyKind.INVALID_UTF8_SEQUENCE,
                    seq_start,
                    seq,
                    out_chars,
                    out_positions,
                    anomalies,
                )
                return
            self._emit_char(decoded, seq_start, byte_offset + 1, out_chars, out_positions)

    def _record_anomaly(
        self,
        kind: DecodeAnomalyKind,
        byte_offset: int,
        raw_bytes: bytes,
        out_chars: list[str],
        out_positions: list[CharPosition],
        anomalies: list[DecodeAnomaly],
    ) -> None:
        self._total_anomalies += 1
        anomalies.append(
            DecodeAnomaly(
                kind=kind,
                byte_offset=byte_offset,
                char_offset=self._char_cursor,
                raw_hex=raw_bytes.hex(),
                replacement="\ufffd",
            )
        )
        self._emit_char("\ufffd", byte_offset, byte_offset + len(raw_bytes), out_chars, out_positions)

    def feed(self, chunk: bytes | bytearray | memoryview) -> StitchedTextSpan:
        raw = bytes(chunk)
        start_char = self._char_cursor
        start_grapheme = self._grapheme_cursor
        start_byte = self._raw_byte_cursor
        out_chars: list[str] = []
        out_positions: list[CharPosition] = []
        anomalies: list[DecodeAnomaly] = []

        for b in raw:
            cur_offset = self._raw_byte_cursor
            self._raw_byte_cursor += 1
            if self._bom_phase:
                self._bom_buf.append(b)
                if _UTF8_BOM.startswith(bytes(self._bom_buf)):
                    if len(self._bom_buf) == len(_UTF8_BOM):
                        self._bom_phase = False
                        self._bom_was_stripped = True
                        self._total_anomalies += 1
                        anomalies.append(
                            DecodeAnomaly(
                                kind=DecodeAnomalyKind.BOM_STRIPPED,
                                byte_offset=0,
                                char_offset=0,
                                raw_hex=_UTF8_BOM.hex(),
                                replacement="",
                            )
                        )
                        self._bom_buf.clear()
                    continue
                self._bom_phase = False
                buffered = bytes(self._bom_buf)
                self._bom_buf.clear()
                base_offset = cur_offset - len(buffered) + 1
                for idx, bb in enumerate(buffered):
                    self._consume_byte(bb, base_offset + idx, out_chars, out_positions, anomalies)
                continue
            self._consume_byte(b, cur_offset, out_chars, out_positions, anomalies)

        return StitchedTextSpan(
            text="".join(out_chars),
            start_char=start_char,
            end_char=self._char_cursor,
            start_grapheme=start_grapheme,
            end_grapheme=self._grapheme_cursor,
            start_byte=start_byte,
            end_byte=self._raw_byte_cursor,
            positions=tuple(out_positions),
            anomalies=tuple(anomalies),
            is_eof=False,
        )

    def finish(self) -> StitchedTextSpan:
        start_char = self._char_cursor
        start_grapheme = self._grapheme_cursor
        start_byte = self._raw_byte_cursor
        out_chars: list[str] = []
        out_positions: list[CharPosition] = []
        anomalies: list[DecodeAnomaly] = []

        if self._bom_phase and self._bom_buf:
            self._bom_phase = False
            buffered = bytes(self._bom_buf)
            self._bom_buf.clear()
            for idx, bb in enumerate(buffered):
                self._consume_byte(bb, idx, out_chars, out_positions, anomalies)

        if self._pending:
            dangling = bytes(self._pending)
            start_off = self._pending_start_byte
            self._pending.clear()
            self._record_anomaly(
                DecodeAnomalyKind.TRUNCATED_EOF_SEQUENCE,
                start_off,
                dangling,
                out_chars,
                out_positions,
                anomalies,
            )

        if self._pending_cr_start is not None:
            cr_start = self._pending_cr_start
            self._pending_cr_start = None
            self._append_final_char("\n", cr_start, cr_start + 1, out_chars, out_positions)

        return StitchedTextSpan(
            text="".join(out_chars),
            start_char=start_char,
            end_char=self._char_cursor,
            start_grapheme=start_grapheme,
            end_grapheme=self._grapheme_cursor,
            start_byte=start_byte,
            end_byte=self._raw_byte_cursor,
            positions=tuple(out_positions),
            anomalies=tuple(anomalies),
            is_eof=True,
        )
