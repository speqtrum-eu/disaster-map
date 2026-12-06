"""Round-trips a DenseMapSnapshot's point cloud through BlobStore against
a real MinIO container -- proves the .ply serialize/upload/download/
deserialize path in src/data_pipeline/blob_store.py actually works end to
end, not just that the code parses.

Needs Docker (MinIO image); skipped otherwise, see docker_support.py.
"""

from __future__ import annotations

import numpy as np
import open3d as o3d
import pytest

from src.data_pipeline.reconstruct import DenseMapSnapshot
from tests.integration.docker_support import (
    docker_daemon_available,
    minio_blob_store,
    minio_container,
)

DOCKER_AVAILABLE = docker_daemon_available()


def _cloud(points: np.ndarray) -> o3d.geometry.PointCloud:
    cloud = o3d.geometry.PointCloud()
    cloud.points = o3d.utility.Vector3dVector(points)
    return cloud


@pytest.mark.skipif(not DOCKER_AVAILABLE, reason="docker not available")
def test_point_cloud_round_trips_through_minio() -> None:
    points = np.array([[0.0, 0.0, 0.0], [1.5, -2.25, 3.75], [-10.0, 20.0, -30.0]], dtype=np.float64)
    snapshot = DenseMapSnapshot(timestamp_s=123.456, point_cloud=_cloud(points), mesh=None)

    with minio_container() as minio:
        blob_store = minio_blob_store(minio, bucket="test-blob-roundtrip")

        key_prefix, has_mesh = blob_store.put_snapshot(snapshot)
        assert has_mesh is False

        restored = blob_store.get_snapshot(snapshot.timestamp_s, key_prefix, has_mesh)

    assert restored.timestamp_s == pytest.approx(snapshot.timestamp_s)
    assert restored.mesh is None
    restored_points = np.asarray(restored.point_cloud.points, dtype=np.float64)
    assert restored_points.shape == points.shape
    # Open3D's default .ply writer is single-precision; float32 round-trip
    # tolerance, not exact equality.
    np.testing.assert_allclose(sorted(restored_points.tolist()), sorted(points.tolist()), atol=1e-4)


@pytest.mark.skipif(not DOCKER_AVAILABLE, reason="docker not available")
def test_mesh_round_trips_through_minio_when_present() -> None:
    points = np.random.default_rng(seed=0).uniform(-5.0, 5.0, size=(200, 3))
    cloud = _cloud(points)
    cloud.estimate_normals()
    mesh, _densities = o3d.geometry.TriangleMesh.create_from_point_cloud_poisson(cloud, depth=6)
    snapshot = DenseMapSnapshot(timestamp_s=7.0, point_cloud=cloud, mesh=mesh)

    with minio_container() as minio:
        blob_store = minio_blob_store(minio, bucket="test-blob-roundtrip-mesh")

        key_prefix, has_mesh = blob_store.put_snapshot(snapshot)
        assert has_mesh is True

        restored = blob_store.get_snapshot(snapshot.timestamp_s, key_prefix, has_mesh)

    assert restored.mesh is not None
    assert len(restored.mesh.vertices) == len(mesh.vertices)
    assert len(restored.mesh.triangles) == len(mesh.triangles)
