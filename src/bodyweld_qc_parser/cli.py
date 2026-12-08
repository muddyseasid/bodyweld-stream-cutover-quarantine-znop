"""Command-line interface for bodyweld_qc_parser (demo, bench, fuzz, serve)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Sequence

from bodyweld_qc_parser.coordinator import run_benchmark, run_demo_workflow, run_fuzz_suite
from bodyweld_qc_parser.http_api import create_server


def default_data_dir() -> str:
    """Resolve writable runtime data directory outside the source tree."""
    env_dir = os.environ.get("DATA_DIR")
    if env_dir:
        return env_dir
    return os.path.join(tempfile.gettempdir(), "bodyweld_qc_parser")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bodyweld-qc-parser",
        description="Automotive body-in-white spot-weld QC ticket stream parser and defect validator.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run realistic multi-VIN streaming demo workflow")
    p_demo.add_argument("--data-dir", default=default_data_dir(), help="SQLite WAL data directory")

    p_bench = sub.add_parser("bench", help="Run streaming throughput, latency, and memory benchmark")
    p_bench.add_argument("--items", type=int, default=600, help="Number of weld tickets to stream")
    p_bench.add_argument("--data-dir", default=default_data_dir(), help="Temporary SQLite WAL directory")

    p_fuzz = sub.add_parser("fuzz", help="Run arbitrary-split equivalence and adversarial recovery fuzzing")
    p_fuzz.add_argument("--seed", type=int, default=42, help="PRNG seed for chunk split fuzzing")
    p_fuzz.add_argument("--iterations", type=int, default=40, help="Randomized equivalence iterations")
    p_fuzz.add_argument("--data-dir", default=default_data_dir(), help="Temporary SQLite WAL directory")

    p_serve = sub.add_parser("serve", help="Start HTTP API server on ThreadingHTTPServer")
    p_serve.add_argument("--host", default="0.0.0.0", help="Bind host address")
    p_serve.add_argument("--port", type=int, default=8000, help="Bind port number")
    p_serve.add_argument("--data-dir", default=default_data_dir(), help="SQLite WAL data directory")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    data_path = Path(args.data_dir)
    data_path.mkdir(parents=True, exist_ok=True)

    if args.command == "demo":
        result = run_demo_workflow(data_path)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.command == "bench":
        result = run_benchmark(items=args.items, data_dir=data_path)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.command == "fuzz":
        result = run_fuzz_suite(seed=args.seed, iterations=args.iterations, data_dir=data_path)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.command == "serve":
        server = create_server(args.host, args.port, data_path)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.coordinator.close()
            server.server_close()
        return 0

    parser.error(f"Unsupported command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
