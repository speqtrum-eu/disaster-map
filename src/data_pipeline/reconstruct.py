"""Dense point cloud + mesh reconstruction from fused SLAM keyframes.

CPU-first by design (Open3D's TSDF/Poisson paths need no GPU at all), with
an optional monocular-depth densification step that runs through ONNX
Runtime on whichever execution provider src.utils.compute selects for the
host (OpenVINO/ROCm/CUDA/CPU) — see docs/architecture.md.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort
import open3d as o3d
from prometheus_client import Counter, Histogram

from src.core.slam_agent import Keyframe
from src.utils.compute import detect_capabilities
from src.utils.config import settings
from src.utils.logging import get_logger

logger = get_logger(__name__)

SNAPSHOT_BUILD_SECONDS = Histogram(
    "disaster_map_snapshot_build_seconds",
    "Wall-clock time to build one DenseMapSnapshot (densify + meshing).",
)

# "degraded" is the graceful-fallback path below: the depth model file is
# missing, so densify() logs a warning and hands back the sparse cloud
# unchanged rather than crashing the stream's pipeline thread. That's the
# right failure mode, but it's silent fleet-wide unless someone's watching
# logs -- this makes it visible on /metrics instead.
DENSIFY_OUTCOME_TOTAL = Counter(
    "disaster_map_densify_outcome_total",
    "Densification outcome: success (depth model ran) vs degraded (model "
    "missing, sparse cloud returned unchanged).",
    ["outcome"],
)

# Depth-Anything-V2-Small ("Depth-Anything-V2-Small-hf", DINOv2-small
# backbone, 24.8M params), Apache-2.0 licensed:
# https://huggingface.co/depth-anything/Depth-Anything-V2-Small-hf
# Chosen over MiDaS-small for license clarity (DA-V2's small checkpoint is
# unambiguously Apache-2.0, vs. MiDaS mixing MIT small checkpoints with
# non-commercial-licensed large ones in the same repo/release) and a
# straightforward ONNX export via `transformers` (no custom op surgery).
# Exported to a fixed square input by scripts/fetch_depth_model.py -- see
# that script and docs/architecture.md for the model card, export details,
# and measured CPU/OpenVINO/ROCm benchmark numbers.
DEPTH_MODEL_PATH = Path("data/models/depth_anything_v2_small.onnx")
DEPTH_MODEL_INPUT_SIZE = 364  # must match scripts/fetch_depth_model.py's --image-size
_IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
_IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)


@dataclass(frozen=True)
class DenseMapSnapshot:
    timestamp_s: float
    point_cloud: o3d.geometry.PointCloud
    mesh: o3d.geometry.TriangleMesh | None


def triangulated_point_cloud(keyframes: list[Keyframe]) -> o3d.geometry.PointCloud:
    """Sparse point cloud straight from SLAM map points (no depth model needed)."""
    points = np.array(
        [p for kf in keyframes for p in kf.map_points],
        dtype=np.float64,
    )
    cloud = o3d.geometry.PointCloud()
    if points.size:
        cloud.points = o3d.utility.Vector3dVector(points)
    return cloud


@lru_cache(maxsize=1)
def _load_depth_session() -> ort.InferenceSession:
    """Load the ONNX depth model once per process.

    Cached because session construction (graph load + EP initialization)
    takes much longer than a single inference pass -- paid once, not per
    keyframe/snapshot.
    """
    if not DEPTH_MODEL_PATH.exists():
        raise FileNotFoundError(
            f"depth model not found at {DEPTH_MODEL_PATH}. Run "
            "`python scripts/fetch_depth_model.py` to download and export it, "
            "then retry."
        )
    caps = detect_capabilities()
    # dict.fromkeys dedupes while preserving order, in case the preferred
    # backend is already CPU. onnxruntime tries providers left-to-right and
    # falls back silently to the next one if a provider's shared libs can't
    # load (e.g. ROCm requested but the host has no ROCm userspace stack
    # installed) -- see docs/architecture.md for what that looks like here.
    providers = list(dict.fromkeys([caps.inference_backend, "CPUExecutionProvider"]))
    session = ort.InferenceSession(str(DEPTH_MODEL_PATH), providers=providers)
    logger.info(
        "densify: requested %s, onnxruntime actually using %s",
        caps.inference_backend,
        session.get_providers(),
    )
    return session


def _estimate_depth(session: ort.InferenceSession, image_bgr: np.ndarray) -> np.ndarray:
    """Run the depth model on one BGR image, returning its native-resolution
    (DEPTH_MODEL_INPUT_SIZE x DEPTH_MODEL_INPUT_SIZE) relative-depth output.
    """
    resized = cv2.resize(
        image_bgr, (DEPTH_MODEL_INPUT_SIZE, DEPTH_MODEL_INPUT_SIZE), interpolation=cv2.INTER_AREA
    )
    rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
    normalized = (rgb - _IMAGENET_MEAN) / _IMAGENET_STD
    batched = normalized.transpose(2, 0, 1)[np.newaxis, ...].astype(np.float32)
    input_name = session.get_inputs()[0].name
    (depth,) = session.run(None, {input_name: batched})
    return np.asarray(depth[0])


def _disparity_to_depth(disparity: np.ndarray, near_m: float, far_m: float) -> np.ndarray:
    """Remap Depth-Anything-V2's relative, affine-invariant disparity output
    (higher value = closer) into a per-frame depth map in [near_m, far_m].

    This is a placeholder scale assumption, not a measurement -- see
    `settings.depth_assumed_near_m`/`depth_assumed_far_m` for why.
    """
    lo, hi = float(disparity.min()), float(disparity.max())
    span = hi - lo
    normalized = (disparity - lo) / span if span > 0 else np.zeros_like(disparity)
    return near_m + (1.0 - normalized) * (far_m - near_m)


def _placeholder_intrinsics(width: int, height: int) -> tuple[float, float, float, float]:
    """Pinhole intrinsics (fx, fy, cx, cy) for a `width`x`height` image.

    See `settings.depth_camera_horizontal_fov_deg`: no real per-camera
    calibration exists yet, so this assumes one shared horizontal FOV,
    square pixels, and a centered principal point for every stream.
    """
    fov_rad = np.radians(settings.depth_camera_horizontal_fov_deg)
    fx = (width / 2.0) / np.tan(fov_rad / 2.0)
    return fx, fx, width / 2.0, height / 2.0


def _backproject_depth(depth: np.ndarray, fx: float, fy: float, cx: float, cy: float) -> np.ndarray:
    """Pinhole back-projection of a depth map into camera-frame (x, y, z)
    points -- x right, y down, z forward (same convention `densify()`
    assumes the keyframe pose's rotation is expressed in).
    """
    height, width = depth.shape
    us, vs = np.meshgrid(np.arange(width, dtype=np.float64), np.arange(height, dtype=np.float64))
    z = depth.astype(np.float64)
    x = (us - cx) * z / fx
    y = (vs - cy) * z / fy
    return np.stack([x, y, z], axis=-1).reshape(-1, 3)


def _quaternion_to_rotation_matrix(x: float, y: float, z: float, w: float) -> np.ndarray:
    """Unit-quaternion -> 3x3 rotation matrix. `Pose.quaternion` is (x, y, z, w)."""
    norm = x * x + y * y + z * z + w * w
    s = 2.0 / norm if norm > 0 else 0.0
    return np.array(
        [
            [1 - s * (y * y + z * z), s * (x * y - z * w), s * (x * z + y * w)],
            [s * (x * y + z * w), 1 - s * (x * x + z * z), s * (y * z - x * w)],
            [s * (x * z - y * w), s * (y * z + x * w), 1 - s * (x * x + y * y)],
        ]
    )


def densify(cloud: o3d.geometry.PointCloud, keyframes: list[Keyframe]) -> o3d.geometry.PointCloud:
    """Monocular-depth densification.

    For every keyframe that carries a source frame image
    (`Keyframe.frame_path`), runs the ONNX depth model, back-projects its
    output into that keyframe's world pose, and merges the resulting points
    with `cloud`. Keyframes without an image (e.g. from a SLAM agent/
    protocol that doesn't supply one) are skipped -- densification is
    additive, never required to produce `cloud` itself.
    """
    usable = [kf for kf in keyframes if kf.frame_path is not None]
    if not usable:
        return cloud

    try:
        session = _load_depth_session()
    except FileNotFoundError as exc:
        # Densification is additive, never required (see docstring) -- this
        # runs unsupervised inside orchestrator.run_stream_pipeline's
        # background thread, where a raised exception would otherwise kill
        # that stream's entire reconstruction loop silently, with no
        # feedback anywhere except a stack trace in server logs. Degrade to
        # "no densification this snapshot" instead; the fetch-the-model
        # instruction in the original message still reaches an operator
        # who's actually watching logs, it just doesn't take the pipeline
        # down with it.
        DENSIFY_OUTCOME_TOTAL.labels(outcome="degraded").inc()
        logger.warning("densify: %s", exc)
        return cloud
    DENSIFY_OUTCOME_TOTAL.labels(outcome="success").inc()
    extra_points: list[np.ndarray] = []
    for kf in usable:
        image_bgr = cv2.imread(str(kf.frame_path))
        if image_bgr is None:
            logger.warning("densify: could not read frame %s, skipping", kf.frame_path)
            continue
        disparity = _estimate_depth(session, image_bgr)
        depth_m = _disparity_to_depth(
            disparity, settings.depth_assumed_near_m, settings.depth_assumed_far_m
        )
        fx, fy, cx, cy = _placeholder_intrinsics(depth_m.shape[1], depth_m.shape[0])
        points_cam = _backproject_depth(depth_m, fx, fy, cx, cy)
        rotation = _quaternion_to_rotation_matrix(*kf.pose.quaternion)
        points_world = points_cam @ rotation.T + np.array(kf.pose.translation)
        extra_points.append(points_world)

    if not extra_points:
        return cloud

    merged = np.vstack(extra_points)
    if len(cloud.points):
        merged = np.vstack([np.asarray(cloud.points), merged])
    densified = o3d.geometry.PointCloud()
    densified.points = o3d.utility.Vector3dVector(merged)
    return densified


def mesh_from_point_cloud(
    cloud: o3d.geometry.PointCloud, poisson_depth: int = 9
) -> o3d.geometry.TriangleMesh | None:
    """Poisson surface reconstruction. CPU-only, needs oriented normals."""
    if len(cloud.points) < 50:
        return None
    cloud.estimate_normals()
    mesh, _densities = o3d.geometry.TriangleMesh.create_from_point_cloud_poisson(
        cloud, depth=poisson_depth
    )
    return mesh


def build_snapshot(timestamp_s: float, keyframes: list[Keyframe]) -> DenseMapSnapshot:
    with SNAPSHOT_BUILD_SECONDS.time():
        cloud = densify(triangulated_point_cloud(keyframes), keyframes)
        mesh = mesh_from_point_cloud(cloud)
    return DenseMapSnapshot(timestamp_s=timestamp_s, point_cloud=cloud, mesh=mesh)
