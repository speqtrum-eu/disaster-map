"""Per-stream SLAM agent.

ORB-SLAM3 (and DVM-SLAM, which uses an ORB-SLAM3-style frontend) is a C++/
CMake project, not a pip package — it is vendored separately under
`third_party/` (not included here; see docs/architecture.md) and built once
per deployment. This module is the Python-side boundary: it talks to a
running agent process over a small newline-delimited JSON protocol on
stdin/stdout, so the rest of the pipeline never links against C++ directly.

A `MockSLAMAgent` is provided so ingestion/fusion/reconstruction can be
developed and tested without the native binary built at all.
"""

from __future__ import annotations

import json
import subprocess  # nosec B404 -- used only with fixed argv, never shell=True
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from src.utils.logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class Pose:
    timestamp_s: float
    translation: tuple[float, float, float]
    quaternion: tuple[float, float, float, float]  # x, y, z, w


@dataclass(frozen=True)
class Keyframe:
    timestamp_s: float
    pose: Pose
    map_points: list[tuple[float, float, float]]
    # Additive, defaulted field: source frame image for this keyframe, used
    # by src.data_pipeline.reconstruct.densify() for monocular-depth
    # back-projection. None for callers/protocols that don't supply one yet
    # (e.g. a NativeSLAMAgent talking to a binary that hasn't been updated
    # to echo it back) -- densify() treats that as "nothing to densify".
    frame_path: Path | None = None


class SLAMAgent(Protocol):
    """One agent instance per ingested stream."""

    def feed_frame(self, timestamp_s: float, frame_path: Path) -> None: ...

    def poll_keyframes(self) -> Iterator[Keyframe]: ...

    def close(self) -> None: ...


class NativeSLAMAgent:
    """Talks to a vendored ORB-SLAM3/DVM-SLAM binary over stdin/stdout.

    Protocol: one JSON object per line.
      → {"frame": "<path>", "timestamp_s": <float>}
      ← {"keyframe": true, "timestamp_s": <float>, "pose": {...}, "map_points": [...]}
    """

    def __init__(self, agent_binary: Path, stream_id: str) -> None:
        # Fixed argv, no shell, no untrusted input.
        self._proc = subprocess.Popen(  # nosec B603
            [str(agent_binary), "--stream-id", stream_id],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._stream_id = stream_id
        # The wire protocol's keyframe response doesn't echo back which
        # frame it came from (that's the vendored binary's protocol, out of
        # scope to change here), so this tracks it client-side by timestamp.
        self._frame_paths: dict[float, Path] = {}

    def feed_frame(self, timestamp_s: float, frame_path: Path) -> None:
        # Type narrowing: PIPE above guarantees this is set.
        assert self._proc.stdin is not None  # nosec B101
        self._frame_paths[timestamp_s] = frame_path
        line = json.dumps({"frame": str(frame_path), "timestamp_s": timestamp_s})
        self._proc.stdin.write(line + "\n")
        self._proc.stdin.flush()

    def poll_keyframes(self) -> Iterator[Keyframe]:
        assert self._proc.stdout is not None  # nosec B101
        while self._proc.poll() is None:
            line = self._proc.stdout.readline()
            if not line:
                break
            msg = json.loads(line)
            if not msg.get("keyframe"):
                continue
            pose = Pose(
                timestamp_s=msg["timestamp_s"],
                translation=tuple(msg["pose"]["translation"]),
                quaternion=tuple(msg["pose"]["quaternion"]),
            )
            yield Keyframe(
                timestamp_s=msg["timestamp_s"],
                pose=pose,
                map_points=[tuple(p) for p in msg["map_points"]],
                frame_path=self._frame_paths.get(msg["timestamp_s"]),
            )

    def close(self) -> None:
        if self._proc.stdin:
            self._proc.stdin.close()
        self._proc.terminate()


class MockSLAMAgent:
    """Deterministic stand-in for development/tests without the native binary."""

    def __init__(self, stream_id: str) -> None:
        self._stream_id = stream_id
        self._pending: list[Keyframe] = []
        self._frame_count = 0

    def feed_frame(self, timestamp_s: float, frame_path: Path) -> None:
        self._frame_count += 1
        if self._frame_count % 10 != 0:
            return
        pose = Pose(
            timestamp_s=timestamp_s,
            translation=(0.1 * self._frame_count, 0.0, 0.0),
            quaternion=(0.0, 0.0, 0.0, 1.0),
        )
        self._pending.append(
            Keyframe(timestamp_s=timestamp_s, pose=pose, map_points=[], frame_path=frame_path)
        )

    def poll_keyframes(self) -> Iterator[Keyframe]:
        while self._pending:
            yield self._pending.pop(0)

    def close(self) -> None:
        logger.info("mock agent %s closed after %d frames", self._stream_id, self._frame_count)
