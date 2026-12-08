"""Contracts for incremental Markdown fence, inline code, and escape scanning."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class LexTokenKind(str, Enum):
    """Token categories emitted by the incremental Markdown fence lexer."""

    PROSE_LINE = "PROSE_LINE"
    FENCE_OPEN = "FENCE_OPEN"
    FENCE_BLOCK = "FENCE_BLOCK"
    FENCE_CLOSE = "FENCE_CLOSE"
    STRAY_FENCE_CLOSE = "STRAY_FENCE_CLOSE"
    RESYNC_MARKER = "RESYNC_MARKER"
    LINE_OVERFLOW = "LINE_OVERFLOW"
    STREAM_EOF = "STREAM_EOF"


@dataclass(frozen=True)
class LexerLimits:
    """Resource caps enforced incrementally during lexical scanning."""

    max_line_chars: int = 8192
    max_block_bytes: int = 32768
    max_nesting_depth: int = 8
    overflow_preview_chars: int = 256

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_line_chars": self.max_line_chars,
            "max_block_bytes": self.max_block_bytes,
            "max_nesting_depth": self.max_nesting_depth,
            "overflow_preview_chars": self.overflow_preview_chars,
        }


@dataclass(frozen=True)
class InlineCodeSpan:
    """Inline backtick span extracted from a welding inspection prose line."""

    content: str
    tick_count: int
    start_char: int
    end_char: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "content": self.content,
            "tick_count": self.tick_count,
            "start_char": self.start_char,
            "end_char": self.end_char,
        }


@dataclass(frozen=True)
class FenceBlockDiagnostics:
    """Structural diagnostics collected while scanning a fenced block."""

    max_nesting_depth: int = 0
    depth_exceeded: bool = False
    quote_error: bool = False
    escape_error: bool = False
    overflowed: bool = False
    unclosed: bool = False
    nested_fence_count: int = 0
    truncated_reason: str = ""

    def has_fault(self) -> bool:
        return (
            self.depth_exceeded
            or self.quote_error
            or self.escape_error
            or self.overflowed
            or self.unclosed
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_nesting_depth": self.max_nesting_depth,
            "depth_exceeded": self.depth_exceeded,
            "quote_error": self.quote_error,
            "escape_error": self.escape_error,
            "overflowed": self.overflowed,
            "unclosed": self.unclosed,
            "nested_fence_count": self.nested_fence_count,
            "truncated_reason": self.truncated_reason,
        }


@dataclass(frozen=True)
class LexToken:
    """Deterministic lexical unit produced by the incremental fence scanner."""

    kind: LexTokenKind
    text: str
    info_tag: str
    start_char: int
    end_char: int
    start_byte: int
    end_byte: int
    line_start: int
    line_end: int
    inline_codes: tuple[InlineCodeSpan, ...] = field(default_factory=tuple)
    diagnostics: FenceBlockDiagnostics | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "text": self.text,
            "info_tag": self.info_tag,
            "start_char": self.start_char,
            "end_char": self.end_char,
            "start_byte": self.start_byte,
            "end_byte": self.end_byte,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "inline_codes": [span.to_dict() for span in self.inline_codes],
            "diagnostics": self.diagnostics.to_dict() if self.diagnostics else None,
        }
