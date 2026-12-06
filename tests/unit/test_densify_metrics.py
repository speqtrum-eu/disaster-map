"""Proves densify()'s success-vs-degraded outcome counter actually moves,
since today the degraded path (missing depth model) is otherwise visible
only as a log line someone has to go looking for -- see reconstruct.py's
DENSIFY_OUTCOME_TOTAL and its graceful-degradation comment in densify().
"""

from __future__ import annotations

import numpy as np
import open3d as o3d
import pytest
from prometheus_client import REGISTRY

from src.core.slam_agent import Keyframe, Pose
from src.data_pipeline import reconstruct


def _outcome_count(outcome: str) -> float:
    value = REGISTRY.get_sample_value("disaster_map_densify_outcome_total", {"outcome": outcome})
    return value or 0.0


def _keyframe_with_frame(frame_path: object) -> Keyframe:
    return Keyframe(
        timestamp_s=1.0,
        pose=Pose(timestamp_s=1.0, translation=(0.0, 0.0, 0.0), quaternion=(0.0, 0.0, 0.0, 1.0)),
        map_points=[],
        frame_path=frame_path,  # type: ignore[arg-type]
    )


class _FakeInput:
    name = "image"


class _FakeSession:
    def __init__(self, depth: np.ndarray) -> None:
        self._depth = depth

    def get_inputs(self) -> list[_FakeInput]:
        return [_FakeInput()]

    def run(self, output_names: object, inputs: object) -> list[np.ndarray]:
        return [self._depth]


def test_densify_degraded_path_increments_degraded_counter(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    reconstruct._load_depth_session.cache_clear()
    monkeypatch.setattr(reconstruct, "DEPTH_MODEL_PATH", tmp_path / "missing.onnx")
    before = _outcome_count("degraded")

    cloud = o3d.geometry.PointCloud()
    result = reconstruct.densify(cloud, [_keyframe_with_frame(tmp_path / "frame.jpg")])

    assert result is cloud  # unchanged -- the graceful-degradation contract
    assert _outcome_count("degraded") == before + 1

    reconstruct._load_depth_session.cache_clear()


def test_densify_success_path_increments_success_counter(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    fake_depth = np.full((1, 4, 4), 7.0, dtype=np.float32)
    monkeypatch.setattr(reconstruct, "_load_depth_session", lambda: _FakeSession(fake_depth))
    monkeypatch.setattr(reconstruct.cv2, "imread", lambda path: np.zeros((8, 8, 3), dtype=np.uint8))
    before = _outcome_count("success")

    cloud = o3d.geometry.PointCloud()
    reconstruct.densify(cloud, [_keyframe_with_frame(tmp_path / "frame.jpg")])

    assert _outcome_count("success") == before + 1
