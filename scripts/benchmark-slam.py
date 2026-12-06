#!/usr/bin/env python3
"""SLAM throughput benchmark. CI target: >= 30 fps (see .github/CONTRIBUTING.md).

Feeds MockSLAMAgent synthetic frames and times keyframe throughput — a real
ORB-SLAM3/DVM-SLAM binary isn't vendored in this repo (see
src/core/slam_agent.py), so this measures the Python-side plumbing, not the
native tracker. Swap in NativeSLAMAgent once the binary is built to get a
real number.
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

from src.core.slam_agent import MockSLAMAgent


def run(iterations: int) -> None:
    agent = MockSLAMAgent(stream_id="benchmark")
    start = time.perf_counter()
    for i in range(iterations):
        agent.feed_frame(timestamp_s=i / 30.0, frame_path=Path(f"/tmp/frame_{i}.jpg"))
        list(agent.poll_keyframes())
    elapsed = time.perf_counter() - start
    fps = iterations / elapsed if elapsed > 0 else float("inf")
    print(f"{iterations} frames in {elapsed:.3f}s ({fps:.1f} fps)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=100)
    args = parser.parse_args()
    run(args.iterations)
