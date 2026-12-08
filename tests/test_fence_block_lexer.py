"""Unit tests for fence_block_lexer."""

from __future__ import annotations

import random
import unittest

from bodyweld_qc_parser.fence_block_lexer import FenceBlockLexer, LexTokenKind, LexerLimits, scan_inline_backticks
from bodyweld_qc_parser.utf8_span_stitcher import Utf8SpanStitcher


def _lex_bytes(raw: bytes, chunk_sizes: list[int], limits: LexerLimits | None = None) -> list[dict]:
    stitcher = Utf8SpanStitcher(strip_bom=True, normalize_crlf=True)
    lexer = FenceBlockLexer(limits=limits)
    tokens = []
    pos = 0
    idx = 0
    while pos < len(raw):
        step = chunk_sizes[idx % len(chunk_sizes)]
        idx += 1
        span = stitcher.feed(raw[pos : pos + step])
        pos += step
        tokens.extend(lexer.feed_span(span))
    tokens.extend(lexer.feed_span(stitcher.finish()))
    return [tok.to_dict() for tok in tokens]


class TestFenceBlockLexer(unittest.TestCase):
    def test_single_byte_random_chunk_and_whole_stream_equivalence(self) -> None:
        raw = (
            "\ufeff巡检说明：`BW-SPAT-03` 焊点 ⌀4.8mm。\r\n"
            "```weld-ticket\r\n"
            '{"ticket_id": "T-1", "force_n": "1,250 N", "notes": "双引号 \\"ok\\" \\u710a"}\r\n'
            "```\r\n"
            "```weld-rework\r\n"
            "ticket_id: T-1\r\n"
            "requested_action: ADVISORY_LOG\r\n"
            "```\r\n"
        ).encode("utf-8")
        rng = random.Random(101)
        rand_sizes = [rng.randint(1, 17) for _ in range(40)]

        t_one = _lex_bytes(raw, [1])
        t_rand = _lex_bytes(raw, rand_sizes)
        t_all = _lex_bytes(raw, [len(raw)])

        self.assertEqual(t_one, t_rand)
        self.assertEqual(t_rand, t_all)
        blocks = [t for t in t_all if t["kind"] == LexTokenKind.FENCE_BLOCK.value]
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0]["info_tag"], "weld-ticket")
        self.assertEqual(blocks[1]["info_tag"], "weld-rework")

    def test_inline_backticks_and_triple_tick_inline_not_treated_as_fence(self) -> None:
        raw = "```BW-SPAT-03``` 行内代码以及 \\`转义反引号 与 `WP-01`。\n".encode("utf-8")
        tokens = _lex_bytes(raw, [1])
        prose = [t for t in tokens if t["kind"] == LexTokenKind.PROSE_LINE.value]
        self.assertEqual(len(prose), 1)
        codes = [c["content"] for c in prose[0]["inline_codes"]]
        self.assertEqual(codes, ["BW-SPAT-03", "WP-01"])
        self.assertEqual(len(scan_inline_backticks("a `x` b ``y``", 10)), 2)

    def test_escaped_quotes_and_unicode_escapes_across_splits(self) -> None:
        good = '```weld-ticket\n{"notes": "quote \\"in\\" \\u710a\\\\end"}\n```\n'.encode("utf-8")
        bad_esc = '```weld-ticket\n{"notes": "bad \\u12ZZ escape"}\n```\n'.encode("utf-8")
        bad_quote = '```weld-ticket\n{"notes": "unclosed string\n```\n'.encode("utf-8")

        good_blk = [t for t in _lex_bytes(good, [1]) if t["kind"] == LexTokenKind.FENCE_BLOCK.value][0]
        self.assertFalse(good_blk["diagnostics"]["quote_error"])
        self.assertFalse(good_blk["diagnostics"]["escape_error"])

        esc_blk = [t for t in _lex_bytes(bad_esc, [1]) if t["kind"] == LexTokenKind.FENCE_BLOCK.value][0]
        self.assertTrue(esc_blk["diagnostics"]["escape_error"])

        q_blk = [t for t in _lex_bytes(bad_quote, [1]) if t["kind"] == LexTokenKind.FENCE_BLOCK.value][0]
        self.assertTrue(q_blk["diagnostics"]["quote_error"])

    def test_nested_four_backtick_fence_and_tilde_fence_matching(self) -> None:
        raw = (
            "````weld-ticket\n"
            '{"ticket_id": "N-1", "notes": "inner snippet"}\n'
            "```note\n"
            "inside\n"
            "````\n"
            "~~~weld-rework\n"
            "ticket_id: N-1\n"
            "requested_action: RELEASE_GATE\n"
            "~~~\n"
        ).encode("utf-8")
        tokens = _lex_bytes(raw, [3])
        blocks = [t for t in tokens if t["kind"] == LexTokenKind.FENCE_BLOCK.value]
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0]["diagnostics"]["nested_fence_count"], 1)
        self.assertFalse(blocks[0]["diagnostics"]["unclosed"])
        self.assertEqual(blocks[1]["info_tag"], "weld-rework")

    def test_excessive_nesting_depth_and_block_byte_overflow_flagged(self) -> None:
        limits = LexerLimits(max_line_chars=128, max_block_bytes=120, max_nesting_depth=4)
        deep = ("```weld-ticket\n" + ("{" * 6) + ("}" * 6) + "\n```\n").encode("utf-8")
        deep_blk = [t for t in _lex_bytes(deep, [2], limits=limits) if t["kind"] == LexTokenKind.FENCE_BLOCK.value][0]
        self.assertTrue(deep_blk["diagnostics"]["depth_exceeded"])
        self.assertEqual(deep_blk["diagnostics"]["max_nesting_depth"], 6)

        big = ("```weld-ticket\n" + ("a: 1234567890\n" * 15) + "```\n").encode("utf-8")
        big_blk = [t for t in _lex_bytes(big, [7], limits=limits) if t["kind"] == LexTokenKind.FENCE_BLOCK.value][0]
        self.assertTrue(big_blk["diagnostics"]["overflowed"])

    def test_unclosed_fence_recovery_on_resync_and_next_ticket(self) -> None:
        raw = (
            "```weld-ticket\n"
            '{"ticket_id": "BROKEN-1"\n'
            "```weld-ticket\n"
            '{"ticket_id": "GOOD-2"}\n'
            "```\n"
            "```weld-ticket\n"
            '{"ticket_id": "BROKEN-3"\n'
            "===RESYNC===\n"
            "恢复说明。\n"
        ).encode("utf-8")
        tokens = _lex_bytes(raw, [1])
        blocks = [t for t in tokens if t["kind"] == LexTokenKind.FENCE_BLOCK.value]
        self.assertEqual(len(blocks), 3)
        self.assertTrue(blocks[0]["diagnostics"]["unclosed"])
        self.assertFalse(blocks[1]["diagnostics"]["unclosed"])
        self.assertTrue(blocks[2]["diagnostics"]["unclosed"])
        resyncs = [t for t in tokens if t["kind"] == LexTokenKind.RESYNC_MARKER.value]
        self.assertEqual(len(resyncs), 1)

    def test_stray_closing_fence_and_apostrophe_in_kv_line(self) -> None:
        raw = (
            "```\n"
            "```weld-ticket\n"
            "ticket_id: KV-1\n"
            "notes: operator's spot check ok\n"
            "```\n"
        ).encode("utf-8")
        tokens = _lex_bytes(raw, [2])
        strays = [t for t in tokens if t["kind"] == LexTokenKind.STRAY_FENCE_CLOSE.value]
        blocks = [t for t in tokens if t["kind"] == LexTokenKind.FENCE_BLOCK.value]
        self.assertEqual(len(strays), 1)
        self.assertEqual(len(blocks), 1)
        self.assertFalse(blocks[0]["diagnostics"]["quote_error"])


if __name__ == "__main__":
    unittest.main()
