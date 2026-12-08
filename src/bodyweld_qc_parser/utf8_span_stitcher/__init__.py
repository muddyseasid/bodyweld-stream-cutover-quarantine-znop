"""Public exports for utf8_span_stitcher."""

from .contracts import (
    CharPosition,
    DecodeAnomaly,
    DecodeAnomalyKind,
    StitcherSnapshot,
    StitchedTextSpan,
)
from .service import Utf8SpanStitcher

__all__ = [
    "CharPosition",
    "DecodeAnomaly",
    "DecodeAnomalyKind",
    "StitcherSnapshot",
    "StitchedTextSpan",
    "Utf8SpanStitcher",
]
