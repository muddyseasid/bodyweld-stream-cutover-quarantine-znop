"""Body-in-white automotive spot-weld QC ticket stream parser and defect validator."""

from .coordinator import (
    StreamIngestOutcome,
    WeldQcCoordinator,
    build_demo_stream_bytes,
    run_benchmark,
    run_demo_workflow,
    run_fuzz_suite,
)

__version__ = "1.0.0"

__all__ = [
    "StreamIngestOutcome",
    "WeldQcCoordinator",
    "__version__",
    "build_demo_stream_bytes",
    "run_benchmark",
    "run_demo_workflow",
    "run_fuzz_suite",
]
