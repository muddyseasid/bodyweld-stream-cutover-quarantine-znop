"""Unit tests for ticket_stage_fsm."""

from __future__ import annotations

import random
import unittest

from bodyweld_qc_parser.fence_block_lexer import FenceBlockLexer
from bodyweld_qc_parser.ticket_stage_fsm import StageEventKind, TicketStage, TicketStageFsm, parse_structured_block
from bodyweld_qc_parser.utf8_span_stitcher import Utf8SpanStitcher


def _run_fsm(raw: bytes, chunk_sizes: list[int]) -> list[dict]:
    stitcher = Utf8SpanStitcher()
    lexer = FenceBlockLexer()
    fsm = TicketStageFsm(vin="LBVFSM000000001", station_id="ST-FSM-01")
    events = []
    pos = 0
    idx = 0
    while pos < len(raw):
        step = chunk_sizes[idx % len(chunk_sizes)]
        idx += 1
        span = stitcher.feed(raw[pos : pos + step])
        pos += step
        events.extend(fsm.feed_tokens(lexer.feed_span(span)))
    events.extend(fsm.feed_tokens(lexer.feed_span(stitcher.finish())))
    return [e.to_dict() for e in events]


class TestTicketStageFsm(unittest.TestCase):
    def test_summary_defect_and_rework_stage_progression(self) -> None:
        raw = (
            "左A柱视觉巡检完成。\n"
            "```weld-ticket\n"
            '{"ticket_id": "T-100", "spot_id": "WP-A1", "zone": "A_PILLAR", "defect_code": "BW-COLD-01"}\n'
            "```\n"
            "```weld-rework\n"
            "ticket_id: T-100\n"
            "requested_action: HOLD_LINE\n"
            "operator_id: OP-07\n"
            "```\n"
        ).encode("utf-8")
        events = _run_fsm(raw, [len(raw)])
        kinds = [e["kind"] for e in events]
        self.assertEqual(kinds, [StageEventKind.SUMMARY_NOTE.value, StageEventKind.TICKET_READY.value])
        tkt = events[1]["ticket"]
        self.assertEqual(tkt["ticket_id"], "T-100")
        self.assertEqual(tkt["requested_action"], "HOLD_LINE")
        self.assertEqual(tkt["raw_format"], "json+kv")

    def test_kv_and_json_multi_defect_parsing_with_comments(self) -> None:
        kv = (
            "ticket_id: KV-MULTI\n"
            "# header comment\n"
            "spot_id: WP-1\n"
            "zone: FLOOR_PAN\n"
            "defect_code: BW-SPAT-03 # cosmetic\n"
            'notes: "contains # hash inside quote"\n'
            "---\n"
            "spot_id: WP-2\n"
            "zone: A_PILLAR\n"
            "defect_code: BW-EDGE-05\n"
        )
        parsed, fmt = parse_structured_block(kv)
        self.assertEqual(fmt, "kv")
        self.assertEqual(parsed["ticket_id"], "KV-MULTI")
        self.assertEqual(len(parsed["defects"]), 2)
        self.assertEqual(parsed["defects"][0]["notes"], "contains # hash inside quote")
        self.assertEqual(parsed["defects"][1]["defect_code"], "BW-EDGE-05")

    def test_arbitrary_split_three_way_event_equivalence(self) -> None:
        raw = (
            "\ufeff综述：`BW-SPAT-03` 外观飞溅；准备记录。\r\n"
            "```weld-ticket\r\n"
            '{"ticket_id": "EQ-01", "defects": [{"spot_id": "WP-1", "zone": "DOOR_RING", '
            '"defect_code": "BW-SPAT-03", "force_n": "3,120 N", "notes": "焊点 \\"良\\""}]}\r\n'
            "```\r\n"
            "```weld-rework\r\n"
            "ticket_id: EQ-01\r\n"
            "requested_action: ADVISORY_LOG\r\n"
            "```\r\n"
        ).encode("utf-8")
        rng = random.Random(77)
        rand_sizes = [rng.randint(1, 17) for _ in range(50)]
        ev_one = _run_fsm(raw, [1])
        ev_rand = _run_fsm(raw, rand_sizes)
        ev_all = _run_fsm(raw, [len(raw)])
        self.assertEqual(ev_one, ev_rand)
        self.assertEqual(ev_rand, ev_all)

    def test_unclosed_fence_and_illegal_stage_transition_recovery(self) -> None:
        raw = (
            "```\n"
            "```weld-ticket\n"
            '{"ticket_id": "BROKEN", "defect_code": "BW-COLD-01"\n'
            "```weld-ticket\n"
            '{"ticket_id": "RECOVERED", "spot_id": "WP-9", "zone": "FLOOR_PAN", "defect_code": "BW-SHIFT-08"}\n'
            "```\n"
        ).encode("utf-8")
        events = _run_fsm(raw, [1])
        faults = [e["fault_code"] for e in events if e["kind"] == StageEventKind.STAGE_FAULT.value]
        ready = [e["ticket"]["ticket_id"] for e in events if e["kind"] == StageEventKind.TICKET_READY.value]
        self.assertIn("ILLEGAL_STRAY_CLOSE", faults)
        self.assertIn("UNCLOSED_FENCE", faults)
        self.assertEqual(ready, ["RECOVERED"])

    def test_orphan_rework_and_unknown_action_emit_stage_faults(self) -> None:
        raw = (
            "```weld-rework\n"
            "ticket_id: MISSING-1\n"
            "requested_action: RELEASE_GATE\n"
            "```\n"
            "```weld-rework\n"
            "ticket_id: BAD-ACT\n"
            "no_defects: true\n"
            "requested_action: FLY_AWAY\n"
            "```\n"
        ).encode("utf-8")
        events = _run_fsm(raw, [5])
        faults = [e["fault_code"] for e in events if e["kind"] == StageEventKind.STAGE_FAULT.value]
        self.assertEqual(faults, ["ORPHAN_REWORK_ACTION", "UNKNOWN_REWORK_ACTION"])

    def test_standalone_defect_ticket_flushed_on_eof_or_new_ticket(self) -> None:
        raw = (
            "```weld-ticket\n"
            '{"ticket_id": "T-1", "spot_id": "WP-1", "zone": "ROOF_RAIL", "defect_code": "BW-SPAT-03"}\n'
            "```\n"
            "```weld-ticket\n"
            '{"ticket_id": "T-2", "spot_id": "WP-2", "zone": "ROOF_RAIL", "defect_code": "BW-EDGE-05"}\n'
            "```\n"
        ).encode("utf-8")
        events = _run_fsm(raw, [9])
        ready_ids = [e["ticket"]["ticket_id"] for e in events if e["kind"] == StageEventKind.TICKET_READY.value]
        self.assertEqual(ready_ids, ["T-1", "T-2"])

    def test_resync_marker_clears_seek_state_for_next_ticket(self) -> None:
        stitcher = Utf8SpanStitcher()
        lexer = FenceBlockLexer()
        fsm = TicketStageFsm(vin="LBVRESYNC00001", station_id="ST-R")
        raw = (
            "```unknown-proto\n"
            "junk\n"
            "```\n"
            "===RESYNC===\n"
            "恢复后巡检记录。\n"
        ).encode("utf-8")
        events = fsm.feed_tokens(lexer.feed_span(stitcher.feed(raw)))
        events.extend(fsm.feed_tokens(lexer.feed_span(stitcher.finish())))
        kinds = [e.kind for e in events]
        self.assertIn(StageEventKind.STAGE_FAULT, kinds)
        self.assertIn(StageEventKind.RESYNC_RECOVERED, kinds)
        self.assertIn(StageEventKind.SUMMARY_NOTE, kinds)
        self.assertEqual(fsm.snapshot().stage, TicketStage.SUMMARY_PROSE)


if __name__ == "__main__":
    unittest.main()
