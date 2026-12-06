from __future__ import annotations

import numpy as np
import open3d as o3d
import pytest

from src.core.slam_agent import Keyframe, Pose
from src.data_pipeline import reconstruct


class _FakeInput:
    name = "image"


class _FakeSession:
    """Duck-types the onnxruntime.InferenceSession surface densify() uses."""

    def __init__(self, depth: np.ndarray) -> None:
        self._depth = depth

    def get_inputs(self) -> list[_FakeInput]:
        return [_FakeInput()]

    def run(self, output_names: object, inputs: object) -> list[np.ndarray]:
        return [self._depth]


def _identity_keyframe(frame_path: object) -> Keyframe:
    return Keyframe(
        timestamp_s=1.0,
        pose=Pose(timestamp_s=1.0, translation=(0.0, 0.0, 0.0), quaternion=(0.0, 0.0, 0.0, 1.0)),
        map_points=[],
        frame_path=frame_path,  # type: ignore[arg-type]
    )


def test_backproject_depth_known_geometry() -> None:
    depth = np.full((3, 5), 4.0)
    points = reconstruct._backproject_depth(depth, fx=2.0, fy=2.0, cx=2.0, cy=1.0)

    center = points[1 * 5 + 2]  # pixel (u=2, v=1) sits exactly on the principal point
    assert np.allclose(center, [0.0, 0.0, 4.0])

    corner = points[0]  # pixel (u=0, v=0)
    assert np.allclose(corner, [-4.0, -2.0, 4.0])


def test_quaternion_identity_is_identity_matrix() -> None:
    rotation = reconstruct._quaternion_to_rotation_matrix(0.0, 0.0, 0.0, 1.0)
    assert np.allclose(rotation, np.eye(3))


def test_quaternion_90_degrees_about_z() -> None:
    half_angle = np.pi / 4
    rotation = reconstruct._quaternion_to_rotation_matrix(
        0.0, 0.0, np.sin(half_angle), np.cos(half_angle)
    )
    rotated = rotation @ np.array([1.0, 0.0, 0.0])
    assert np.allclose(rotated, [0.0, 1.0, 0.0], atol=1e-10)


def test_disparity_to_depth_maps_extremes() -> None:
    disparity = np.array([[0.0, 1.0], [2.0, 3.0]])
    depth = reconstruct._disparity_to_depth(disparity, near_m=1.0, far_m=5.0)
    assert np.isclose(depth[1, 1], 1.0)  # highest disparity (closest) -> near_m
    assert np.isclose(depth[0, 0], 5.0)  # lowest disparity (farthest) -> far_m


def test_disparity_to_depth_constant_input_maps_to_far() -> None:
    disparity = np.full((2, 2), 5.0)
    depth = reconstruct._disparity_to_depth(disparity, near_m=1.0, far_m=5.0)
    assert np.allclose(depth, 5.0)


def test_densify_skips_keyframes_without_frame_path() -> None:
    cloud = o3d.geometry.PointCloud()
    cloud.points = o3d.utility.Vector3dVector(np.array([[1.0, 2.0, 3.0]]))
    keyframe = Keyframe(
        timestamp_s=1.0,
        pose=Pose(timestamp_s=1.0, translation=(0.0, 0.0, 0.0), quaternion=(0.0, 0.0, 0.0, 1.0)),
        map_points=[],
    )

    result = reconstruct.densify(cloud, [keyframe])

    assert result is cloud


def test_densify_backprojects_and_merges_points(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    # Small, round numbers throughout so expected coordinates are exact.
    monkeypatch.setattr(reconstruct, "DEPTH_MODEL_INPUT_SIZE", 4)
    monkeypatch.setattr(reconstruct.settings, "depth_camera_horizontal_fov_deg", 90.0)
    monkeypatch.setattr(reconstruct.settings, "depth_assumed_near_m", 2.0)
    monkeypatch.setattr(reconstruct.settings, "depth_assumed_far_m", 2.0)

    fake_depth = np.full((1, 4, 4), 7.0, dtype=np.float32)
    monkeypatch.setattr(reconstruct, "_load_depth_session", lambda: _FakeSession(fake_depth))
    dummy_image = np.zeros((8, 8, 3), dtype=np.uint8)
    monkeypatch.setattr(reconstruct.cv2, "imread", lambda path: dummy_image)

    cloud = o3d.geometry.PointCloud()
    cloud.points = o3d.utility.Vector3dVector(np.array([[9.0, 9.0, 9.0]]))
    keyframe = _identity_keyframe(tmp_path / "frame.jpg")

    result = reconstruct.densify(cloud, [keyframe])
    points = np.asarray(result.points)

    assert points.shape == (17, 3)  # 1 original point + 4x4 back-projected points
    assert any(np.allclose(p, [9.0, 9.0, 9.0]) for p in points)  # original point preserved

    # fov=90deg, width=height=4 -> fx=fy=2.0, cx=cy=2.0 (see _placeholder_intrinsics).
    # near_m == far_m == 2.0 -> every pixel back-projects to depth 2.0 regardless
    # of the (constant, irrelevant here) fake disparity.
    assert any(np.allclose(p, [0.0, 0.0, 2.0]) for p in points)  # pixel (u=2, v=2)
    assert any(np.allclose(p, [-2.0, -2.0, 2.0]) for p in points)  # pixel (u=0, v=0)


def test_densify_warns_and_skips_unreadable_frame(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(
        reconstruct, "_load_depth_session", lambda: _FakeSession(np.zeros((1, 4, 4)))
    )
    monkeypatch.setattr(reconstruct.cv2, "imread", lambda path: None)

    cloud = o3d.geometry.PointCloud()
    result = reconstruct.densify(cloud, [_identity_keyframe(tmp_path / "missing.jpg")])

    assert len(result.points) == 0


def test_load_depth_session_raises_actionable_error_when_model_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    reconstruct._load_depth_session.cache_clear()
    monkeypatch.setattr(reconstruct, "DEPTH_MODEL_PATH", tmp_path / "missing.onnx")

    with pytest.raises(FileNotFoundError, match="fetch_depth_model.py"):
        reconstruct._load_depth_session()

    reconstruct._load_depth_session.cache_clear()
