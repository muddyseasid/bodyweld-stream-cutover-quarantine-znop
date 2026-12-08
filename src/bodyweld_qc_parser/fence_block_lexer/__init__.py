"""Public exports for fence_block_lexer."""

from .contracts import (
    FenceBlockDiagnostics,
    InlineCodeSpan,
    LexToken,
    LexTokenKind,
    LexerLimits,
)
from .service import FenceBlockLexer, scan_inline_backticks

__all__ = [
    "FenceBlockDiagnostics",
    "FenceBlockLexer",
    "InlineCodeSpan",
    "LexToken",
    "LexTokenKind",
    "LexerLimits",
    "scan_inline_backticks",
]
