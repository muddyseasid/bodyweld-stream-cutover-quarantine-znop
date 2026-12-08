"""Incremental Markdown fence, inline backtick, and escaped string lexer."""

from __future__ import annotations

import re

from bodyweld_qc_parser.utf8_span_stitcher.contracts import CharPosition, StitchedTextSpan

from .contracts import FenceBlockDiagnostics, InlineCodeSpan, LexToken, LexTokenKind, LexerLimits

_FENCE_LINE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_RESYNC_MARKERS = frozenset({"===RESYNC===", "---TICKET---", "<<<RESYNC>>>"})
_VALID_ESCAPES = frozenset({'"', "'", "\\", "/", "b", "f", "n", "r", "t", "u"})
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def scan_inline_backticks(line: str, line_start_char: int) -> tuple[InlineCodeSpan, ...]:
    """Extract Markdown inline backtick spans with exact character offsets."""
    spans: list[InlineCodeSpan] = []
    n = len(line)
    i = 0
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n and line[i + 1] == "`":
            i += 2
            continue
        if ch != "`":
            i += 1
            continue
        tick_start = i
        while i < n and line[i] == "`":
            i += 1
        tick_len = i - tick_start
        search = i
        found = -1
        while search < n:
            if line[search] == "`":
                c_start = search
                while search < n and line[search] == "`":
                    search += 1
                if search - c_start == tick_len:
                    found = c_start
                    break
            else:
                search += 1
        if found != -1:
            content = line[i:found].strip()
            spans.append(
                InlineCodeSpan(
                    content=content,
                    tick_count=tick_len,
                    start_char=line_start_char + tick_start,
                    end_char=line_start_char + found + tick_len,
                )
            )
            i = found + tick_len
    return tuple(spans)


class FenceBlockLexer:
    """Character-by-character incremental lexer invariant to chunk boundaries."""

    def __init__(self, limits: LexerLimits | None = None) -> None:
        self._limits = limits or LexerLimits()
        self.reset()

    def reset(self) -> None:
        self._line_chars: list[str] = []
        self._line_start_char: int | None = None
        self._line_end_char: int = 0
        self._line_start_byte: int | None = None
        self._line_end_byte: int = 0
        self._line_overflowed: bool = False
        self._line_no: int = 1
        self._in_fence: bool = False
        self._fence_char: str = ""
        self._fence_len: int = 0
        self._info_tag: str = ""
        self._block_lines: list[str] = []
        self._block_start_char: int = 0
        self._block_start_byte: int = 0
        self._block_start_line: int = 1
        self._block_bytes: int = 0
        self._brace_depth: int = 0
        self._bracket_depth: int = 0
        self._max_depth: int = 0
        self._depth_exceeded: bool = False
        self._quote_error: bool = False
        self._escape_error: bool = False
        self._block_overflowed: bool = False
        self._nested_fence_count: int = 0

    @property
    def in_fence(self) -> bool:
        return self._in_fence

    def partial_excerpt(self) -> str:
        """Return currently buffered incomplete fence or line text for stale-frame diagnostics."""
        parts = list(self._block_lines)
        if self._line_chars:
            parts.append("".join(self._line_chars))
        return "\n".join(parts)[: self._limits.overflow_preview_chars]

    def feed_span(self, span: StitchedTextSpan) -> list[LexToken]:
        tokens: list[LexToken] = []
        if span.positions:
            for pos in span.positions:
                self._consume_char(pos, tokens)
        else:
            byte_cursor = span.start_byte
            for offset, ch in enumerate(span.text):
                enc_len = len(ch.encode("utf-8"))
                pos = CharPosition(
                    char=ch,
                    char_offset=span.start_char + offset,
                    grapheme_offset=span.start_grapheme + offset,
                    byte_start=byte_cursor,
                    byte_end=byte_cursor + enc_len,
                )
                byte_cursor += enc_len
                self._consume_char(pos, tokens)
        if span.is_eof:
            tokens.extend(self.finish())
        return tokens

    def finish(self) -> list[LexToken]:
        tokens: list[LexToken] = []
        if self._line_start_char is not None:
            self._flush_line(tokens, ended_with_newline=False)
        if self._in_fence:
            tokens.append(self._emit_block_token(unclosed=True, truncated_reason="EOF_UNCLOSED_FENCE"))
            self._clear_fence_state()
        tokens.append(
            LexToken(
                kind=LexTokenKind.STREAM_EOF,
                text="",
                info_tag="",
                start_char=self._line_end_char,
                end_char=self._line_end_char,
                start_byte=self._line_end_byte,
                end_byte=self._line_end_byte,
                line_start=self._line_no,
                line_end=self._line_no,
            )
        )
        return tokens

    def _consume_char(self, pos: CharPosition, out: list[LexToken]) -> None:
        if self._line_start_char is None:
            self._line_start_char = pos.char_offset
            self._line_start_byte = pos.byte_start
        self._line_end_char = pos.char_offset + 1
        self._line_end_byte = pos.byte_end

        if pos.char == "\n":
            self._flush_line(out, ended_with_newline=True)
            self._line_no += 1
            return

        if len(self._line_chars) < self._limits.max_line_chars:
            self._line_chars.append(pos.char)
        else:
            self._line_overflowed = True

    def _flush_line(self, out: list[LexToken], ended_with_newline: bool) -> None:
        line_text = "".join(self._line_chars)
        start_char = self._line_start_char if self._line_start_char is not None else self._line_end_char
        end_char = self._line_end_char - (1 if ended_with_newline else 0)
        start_byte = self._line_start_byte if self._line_start_byte is not None else self._line_end_byte
        end_byte = self._line_end_byte
        overflowed = self._line_overflowed

        self._line_chars.clear()
        self._line_start_char = None
        self._line_start_byte = None
        self._line_overflowed = False

        if overflowed and not self._in_fence:
            out.append(
                LexToken(
                    kind=LexTokenKind.LINE_OVERFLOW,
                    text=line_text[: self._limits.overflow_preview_chars],
                    info_tag="",
                    start_char=start_char,
                    end_char=end_char,
                    start_byte=start_byte,
                    end_byte=end_byte,
                    line_start=self._line_no,
                    line_end=self._line_no,
                )
            )
            return

        if not self._in_fence:
            self._handle_outside_line(line_text, start_char, end_char, start_byte, end_byte, out)
        else:
            self._handle_inside_fence_line(line_text, start_char, end_char, start_byte, end_byte, overflowed, out)

    def _handle_outside_line(
        self,
        line: str,
        start_char: int,
        end_char: int,
        start_byte: int,
        end_byte: int,
        out: list[LexToken],
    ) -> None:
        stripped = line.strip()
        if stripped in _RESYNC_MARKERS:
            out.append(
                LexToken(
                    kind=LexTokenKind.RESYNC_MARKER,
                    text=stripped,
                    info_tag="",
                    start_char=start_char,
                    end_char=end_char,
                    start_byte=start_byte,
                    end_byte=end_byte,
                    line_start=self._line_no,
                    line_end=self._line_no,
                )
            )
            return

        match = _FENCE_LINE_RE.match(line)
        if match:
            marker, tail = match.group(1), match.group(2)
            fence_char = marker[0]
            info_tag = tail.strip()
            # Inline code span on a single line (e.g. ```BW-COLD-01```) stays prose.
            if fence_char == "`" and "`" in tail:
                inline_codes = scan_inline_backticks(line, start_char)
                out.append(
                    LexToken(
                        kind=LexTokenKind.PROSE_LINE,
                        text=line,
                        info_tag="",
                        start_char=start_char,
                        end_char=end_char,
                        start_byte=start_byte,
                        end_byte=end_byte,
                        line_start=self._line_no,
                        line_end=self._line_no,
                        inline_codes=inline_codes,
                    )
                )
                return
            if not info_tag:
                out.append(
                    LexToken(
                        kind=LexTokenKind.STRAY_FENCE_CLOSE,
                        text=line,
                        info_tag="",
                        start_char=start_char,
                        end_char=end_char,
                        start_byte=start_byte,
                        end_byte=end_byte,
                        line_start=self._line_no,
                        line_end=self._line_no,
                    )
                )
                return
            self._open_fence(fence_char, len(marker), info_tag, start_char, start_byte, out, end_char, end_byte)
            return

        inline_codes = scan_inline_backticks(line, start_char)
        out.append(
            LexToken(
                kind=LexTokenKind.PROSE_LINE,
                text=line,
                info_tag="",
                start_char=start_char,
                end_char=end_char,
                start_byte=start_byte,
                end_byte=end_byte,
                line_start=self._line_no,
                line_end=self._line_no,
                inline_codes=inline_codes,
            )
        )

    def _open_fence(
        self,
        fence_char: str,
        fence_len: int,
        info_tag: str,
        start_char: int,
        start_byte: int,
        out: list[LexToken],
        end_char: int,
        end_byte: int,
    ) -> None:
        self._in_fence = True
        self._fence_char = fence_char
        self._fence_len = fence_len
        self._info_tag = info_tag.split()[0].lower()
        self._block_lines = []
        self._block_start_char = start_char
        self._block_start_byte = start_byte
        self._block_start_line = self._line_no
        self._block_bytes = 0
        self._brace_depth = 0
        self._bracket_depth = 0
        self._max_depth = 0
        self._depth_exceeded = False
        self._quote_error = False
        self._escape_error = False
        self._block_overflowed = False
        self._nested_fence_count = 0
        out.append(
            LexToken(
                kind=LexTokenKind.FENCE_OPEN,
                text=fence_char * fence_len + info_tag,
                info_tag=self._info_tag,
                start_char=start_char,
                end_char=end_char,
                start_byte=start_byte,
                end_byte=end_byte,
                line_start=self._line_no,
                line_end=self._line_no,
            )
        )

    def _handle_inside_fence_line(
        self,
        line: str,
        start_char: int,
        end_char: int,
        start_byte: int,
        end_byte: int,
        line_overflowed: bool,
        out: list[LexToken],
    ) -> None:
        stripped = line.strip()
        if stripped in _RESYNC_MARKERS:
            out.append(self._emit_block_token(unclosed=True, truncated_reason="RESYNC_ABORTED_FENCE"))
            self._clear_fence_state()
            out.append(
                LexToken(
                    kind=LexTokenKind.RESYNC_MARKER,
                    text=stripped,
                    info_tag="",
                    start_char=start_char,
                    end_char=end_char,
                    start_byte=start_byte,
                    end_byte=end_byte,
                    line_start=self._line_no,
                    line_end=self._line_no,
                )
            )
            return

        match = _FENCE_LINE_RE.match(line)
        if match:
            marker, tail = match.group(1), match.group(2)
            if marker[0] == self._fence_char and len(marker) >= self._fence_len and not tail.strip():
                out.append(self._emit_block_token(unclosed=False, truncated_reason=""))
                out.append(
                    LexToken(
                        kind=LexTokenKind.FENCE_CLOSE,
                        text=marker,
                        info_tag=self._info_tag,
                        start_char=start_char,
                        end_char=end_char,
                        start_byte=start_byte,
                        end_byte=end_byte,
                        line_start=self._line_no,
                        line_end=self._line_no,
                    )
                )
                self._clear_fence_state()
                return
            next_tag = tail.strip().split()[0].lower() if tail.strip() else ""
            if (
                marker[0] == self._fence_char
                and len(marker) == self._fence_len
                and self._info_tag.startswith("weld-")
                and next_tag.startswith("weld-")
            ):
                out.append(self._emit_block_token(unclosed=True, truncated_reason="UNCLOSED_BEFORE_NEXT_TICKET"))
                self._clear_fence_state()
                self._open_fence(marker[0], len(marker), tail.strip(), start_char, start_byte, out, end_char, end_byte)
                return
            self._nested_fence_count += 1

        if line_overflowed:
            self._block_overflowed = True

        line_byte_len = len(line.encode("utf-8")) + 1
        self._block_bytes += line_byte_len
        if self._block_bytes > self._limits.max_block_bytes:
            self._block_overflowed = True
        else:
            self._scan_structural_line(line)
            self._block_lines.append(line)

    def _scan_structural_line(self, line: str) -> None:
        in_quote = False
        quote_char = ""
        escape_pending = False
        unicode_hex_left = 0

        prev_ch = ""
        for ch in line:
            if unicode_hex_left > 0:
                if ch not in _HEX_CHARS:
                    self._escape_error = True
                    unicode_hex_left = 0
                else:
                    unicode_hex_left -= 1
                prev_ch = ch
                continue

            if escape_pending:
                escape_pending = False
                if ch not in _VALID_ESCAPES:
                    self._escape_error = True
                elif ch == "u":
                    unicode_hex_left = 4
                prev_ch = ch
                continue

            if in_quote:
                if ch == "\\":
                    escape_pending = True
                elif ch == quote_char:
                    in_quote = False
                    quote_char = ""
                prev_ch = ch
                continue

            if ch == '"':
                in_quote = True
                quote_char = '"'
            elif ch == "'" and prev_ch in ("", " ", "\t", ":", "=", "[", ","):
                in_quote = True
                quote_char = "'"
            elif ch == "{":
                self._brace_depth += 1
                self._update_depth()
            elif ch == "}":
                self._brace_depth = max(0, self._brace_depth - 1)
            elif ch == "[":
                self._bracket_depth += 1
                self._update_depth()
            elif ch == "]":
                self._bracket_depth = max(0, self._bracket_depth - 1)
            prev_ch = ch

        if escape_pending or unicode_hex_left > 0:
            self._escape_error = True
        if in_quote:
            self._quote_error = True

    def _update_depth(self) -> None:
        depth = self._brace_depth + self._bracket_depth
        if depth > self._max_depth:
            self._max_depth = depth
        if depth > self._limits.max_nesting_depth:
            self._depth_exceeded = True

    def _emit_block_token(self, unclosed: bool, truncated_reason: str) -> LexToken:
        payload = "\n".join(self._block_lines)
        if self._block_overflowed:
            payload = payload[: self._limits.overflow_preview_chars]
        diag = FenceBlockDiagnostics(
            max_nesting_depth=self._max_depth,
            depth_exceeded=self._depth_exceeded,
            quote_error=self._quote_error,
            escape_error=self._escape_error,
            overflowed=self._block_overflowed,
            unclosed=unclosed,
            nested_fence_count=self._nested_fence_count,
            truncated_reason=truncated_reason,
        )
        return LexToken(
            kind=LexTokenKind.FENCE_BLOCK,
            text=payload,
            info_tag=self._info_tag,
            start_char=self._block_start_char,
            end_char=self._line_end_char,
            start_byte=self._block_start_byte,
            end_byte=self._line_end_byte,
            line_start=self._block_start_line,
            line_end=self._line_no,
            diagnostics=diag,
        )

    def _clear_fence_state(self) -> None:
        self._in_fence = False
        self._fence_char = ""
        self._fence_len = 0
        self._info_tag = ""
        self._block_lines = []
        self._block_bytes = 0
        self._brace_depth = 0
        self._bracket_depth = 0
        self._max_depth = 0
        self._depth_exceeded = False
        self._quote_error = False
        self._escape_error = False
        self._block_overflowed = False
        self._nested_fence_count = 0
