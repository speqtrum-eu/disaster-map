#!/usr/bin/env python3
"""End-to-end latency benchmark: frame capture -> pose output.

CI target: <= 50ms (see .github/CONTRIBUTING.md). Measures the
ingest -> MockSLAMAgent path; swap in NativeSLAMAgent for a real number
once the native binary is built (see src/core/slam_agent.py).
"""

from __future__ import annotations

import argparse
import statistics
import time
from pathlib import Path

from src.core.slam_agent import MockSLAMAgent


def run(iterations: int) -> None:
    agent = MockSLAMAgent(stream_id="benchmark")
    latencies_ms: list[float] = []
    for i in range(iterations):
        start = time.perf_counter()
        agent.feed_frame(timestamp_s=i / 30.0, frame_path=Path(f"/tmp/frame_{i}.jpg"))
        list(agent.poll_keyframes())
        latencies_ms.append((time.perf_counter() - start) * 1000)

    print(f"p50={statistics.median(latencies_ms):.2f}ms p99={_p99(latencies_ms):.2f}ms")


def _p99(values: list[float]) -> float:
    return sorted(values)[int(len(values) * 0.99) - 1] if values else 0.0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=20)
    args = parser.parse_args()
    run(args.iterations)
