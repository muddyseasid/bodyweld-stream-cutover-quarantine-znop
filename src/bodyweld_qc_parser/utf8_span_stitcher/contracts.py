"""Contracts for incremental UTF-8 multi-byte stitching and exact offset tracking."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class DecodeAnomalyKind(str, Enum):
    """Types of byte-level anomalies observed during incremental decoding."""

    BOM_STRIPPED = "BOM_STRIPPED"
    INVALID_UTF8_SEQUENCE = "INVALID_UTF8_SEQUENCE"
    TRUNCATED_EOF_SEQUENCE = "TRUNCATED_EOF_SEQUENCE"
    OVERLONG_OR_SURROGATE = "OVERLONG_OR_SURROGATE"


@dataclass(frozen=True)
class DecodeAnomaly:
    """Audit record for a recovered byte-level anomaly."""

    kind: DecodeAnomalyKind
    byte_offset: int
    char_offset: int
    raw_hex: str
    replacement: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "byte_offset": self.byte_offset,
            "char_offset": self.char_offset,
            "raw_hex": self.raw_hex,
            "replacement": self.replacement,
        }


@dataclass(frozen=True, slots=True)
class CharPosition:
    """Exact source coordinates for a single decoded character."""

    char: str
    char_offset: int
    grapheme_offset: int
    byte_start: int
    byte_end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "char": self.char,
            "char_offset": self.char_offset,
            "grapheme_offset": self.grapheme_offset,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
        }


@dataclass(frozen=True)
class StitchedTextSpan:
    """Decoded text chunk with exact byte, character, and grapheme span boundaries."""

    text: str
    start_char: int
    end_char: int
    start_grapheme: int
    end_grapheme: int
    start_byte: int
    end_byte: int
    positions: tuple[CharPosition, ...] = field(default_factory=tuple)
    anomalies: tuple[DecodeAnomaly, ...] = field(default_factory=tuple)
    is_eof: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "start_char": self.start_char,
            "end_char": self.end_char,
            "start_grapheme": self.start_grapheme,
            "end_grapheme": self.end_grapheme,
            "start_byte": self.start_byte,
            "end_byte": self.end_byte,
            "anomaly_count": len(self.anomalies),
            "is_eof": self.is_eof,
        }


@dataclass(frozen=True)
class StitcherSnapshot:
    """Diagnostic telemetry of the incremental UTF-8 stitcher state."""

    bytes_consumed: int
    chars_emitted: int
    graphemes_emitted: int
    pending_byte_count: int
    bom_stripped: bool
    anomaly_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "bytes_consumed": self.bytes_consumed,
            "chars_emitted": self.chars_emitted,
            "graphemes_emitted": self.graphemes_emitted,
            "pending_byte_count": self.pending_byte_count,
            "bom_stripped": self.bom_stripped,
            "anomaly_count": self.anomaly_count,
        }
