"""Unit tests for utf8_span_stitcher."""

from __future__ import annotations

import random
import unittest

from bodyweld_qc_parser.utf8_span_stitcher import DecodeAnomalyKind, Utf8SpanStitcher


def _stitch_with_chunks(raw: bytes, chunk_sizes: list[int]) -> tuple[str, list[tuple[str, int, int, int, int]], list[str]]:
    stitcher = Utf8SpanStitcher(strip_bom=True, normalize_crlf=True)
    text_parts: list[str] = []
    coords: list[tuple[str, int, int, int, int]] = []
    anomaly_kinds: list[str] = []
    cursor = 0
    idx = 0
    while cursor < len(raw):
        step = chunk_sizes[idx % len(chunk_sizes)]
        idx += 1
        span = stitcher.feed(raw[cursor : cursor + step])
        cursor += step
        text_parts.append(span.text)
        for p in span.positions:
            coords.append((p.char, p.char_offset, p.grapheme_offset, p.byte_start, p.byte_end))
        anomaly_kinds.extend(a.kind.value for a in span.anomalies)
    end_span = stitcher.finish()
    text_parts.append(end_span.text)
    for p in end_span.positions:
        coords.append((p.char, p.char_offset, p.grapheme_offset, p.byte_start, p.byte_end))
    anomaly_kinds.extend(a.kind.value for a in end_span.anomalies)
    return "".join(text_parts), coords, anomaly_kinds


class TestUtf8SpanStitcher(unittest.TestCase):
    def test_multibyte_cjk_and_weld_symbol_cross_chunk_offsets(self) -> None:
        sample = "焊点A柱熔核⌀4.8mm±0.1mm⚡电阻Ω扩展𠀀结束".encode("utf-8")
        whole_text, whole_coords, _ = _stitch_with_chunks(sample, [len(sample)])
        byte_text, byte_coords, _ = _stitch_with_chunks(sample, [1])
        rng = random.Random(9504)
        rand_sizes = [rng.randint(1, 5) for _ in range(30)]
        rand_text, rand_coords, _ = _stitch_with_chunks(sample, rand_sizes)

        self.assertEqual(whole_text, byte_text)
        self.assertEqual(whole_text, rand_text)
        self.assertEqual(whole_coords, byte_coords)
        self.assertEqual(whole_coords, rand_coords)
        self.assertEqual(whole_coords[0][3], 0)
        self.assertEqual(whole_coords[-1][4], len(sample))

    def test_split_utf8_bom_and_crlf_normalization(self) -> None:
        raw = b"\xef\xbb\xbfline1\r\nline2\r\n"
        t_one, c_one, a_one = _stitch_with_chunks(raw, [1])
        t_all, c_all, a_all = _stitch_with_chunks(raw, [len(raw)])

        self.assertEqual(t_one, "line1\nline2\n")
        self.assertEqual(t_one, t_all)
        self.assertEqual(c_one, c_all)
        self.assertEqual(a_one, [DecodeAnomalyKind.BOM_STRIPPED.value])
        self.assertEqual(a_one, a_all)
        # First decoded character starts at byte 3 (after BOM) and char offset 0
        self.assertEqual(c_one[0], ("l", 0, 0, 3, 4))

    def test_non_bom_ef_prefix_is_preserved_accurately(self) -> None:
        # Fullwidth exclamation '！' is \xef\xbc\x81 (starts with \xef like BOM)
        raw = "！焊点复检".encode("utf-8")
        t_one, c_one, a_one = _stitch_with_chunks(raw, [1])
        t_all, c_all, a_all = _stitch_with_chunks(raw, [len(raw)])
        self.assertEqual(t_one, "！焊点复检")
        self.assertEqual(t_one, t_all)
        self.assertEqual(c_one, c_all)
        self.assertEqual(a_one, [])
        self.assertEqual(a_all, [])

    def test_combining_marks_and_zwj_grapheme_offsets_invariant(self) -> None:
        raw = "re\u0301sume\u0301👨\u200d🔧焊".encode("utf-8")
        t1, c1, _ = _stitch_with_chunks(raw, [1])
        t2, c2, _ = _stitch_with_chunks(raw, [3, 2, 1])
        t3, c3, _ = _stitch_with_chunks(raw, [len(raw)])
        self.assertEqual(t1, t2)
        self.assertEqual(t2, t3)
        self.assertEqual(c1, c2)
        self.assertEqual(c2, c3)
        # 'e' and combining acute share the same grapheme index
        self.assertEqual(c1[1][2], c1[2][2])

    def test_invalid_continuation_byte_recovery_preserves_offsets(self) -> None:
        # \xe4\xb8 truncated before ASCII 'A', followed by valid '焊'
        raw = b"\xe4\xb8A" + "焊".encode("utf-8")
        t_one, c_one, a_one = _stitch_with_chunks(raw, [1])
        t_all, c_all, a_all = _stitch_with_chunks(raw, [len(raw)])
        self.assertEqual(t_one, "\ufffdA焊")
        self.assertEqual(t_one, t_all)
        self.assertEqual(c_one, c_all)
        self.assertEqual(a_one, [DecodeAnomalyKind.INVALID_UTF8_SEQUENCE.value])
        self.assertEqual(a_one, a_all)

    def test_truncated_eof_multibyte_and_trailing_cr_flush(self) -> None:
        raw = b"OK\r"
        t1, c1, _ = _stitch_with_chunks(raw, [1])
        self.assertEqual(t1, "OK\n")
        self.assertEqual(len(c1), 3)

        trunc = b"abc\xe4\xb8"
        t2, c2, a2 = _stitch_with_chunks(trunc, [1])
        t3, c3, a3 = _stitch_with_chunks(trunc, [len(trunc)])
        self.assertEqual(t2, "abc\ufffd")
        self.assertEqual(t2, t3)
        self.assertEqual(c2, c3)
        self.assertEqual(a2, [DecodeAnomalyKind.TRUNCATED_EOF_SEQUENCE.value])
        self.assertEqual(a2, a3)

    def test_overlong_and_surrogate_utf8_bytes_replaced(self) -> None:
        # \xc0\xaf (overlong '/') + \xed\xa0\x80 (UTF-16 surrogate in UTF-8) + valid 'X'
        raw = b"\xc0\xaf\xed\xa0\x80X"
        t1, c1, a1 = _stitch_with_chunks(raw, [1])
        t2, c2, a2 = _stitch_with_chunks(raw, [len(raw)])
        self.assertEqual(t1, t2)
        self.assertEqual(c1, c2)
        self.assertEqual(a1, a2)
        self.assertTrue(t1.endswith("X"))
        self.assertIn(DecodeAnomalyKind.OVERLONG_OR_SURROGATE.value, a1)


if __name__ == "__main__":
    unittest.main()
