"""MinIO-backed blob storage for dense map snapshots.

`DenseMapSnapshot` (src/data_pipeline/reconstruct.py) wraps Open3D
`PointCloud`/`TriangleMesh` objects, which aren't DB-storable -- serialize
each to `.ply` (Open3D's own format, via a temp file since Open3D's I/O
needs a filesystem path, not an in-memory buffer) and push the bytes to
MinIO through boto3's S3-compatible client. Only the resulting object-key
prefix is kept in Postgres (`models.TimelineEntryRow.snapshot_blob_key`).
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import boto3
import open3d as o3d

from src.data_pipeline.reconstruct import DenseMapSnapshot
from src.utils.config import settings

CLOUD_FILENAME = "cloud.ply"
MESH_FILENAME = "mesh.ply"


class BlobStore:
    def __init__(
        self,
        endpoint: str | None = None,
        bucket: str | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
    ) -> None:
        self._bucket = bucket or settings.object_storage_bucket
        resolved_endpoint = endpoint or settings.object_storage_endpoint
        self._client = boto3.client(
            "s3",
            endpoint_url=f"http://{resolved_endpoint}",
            aws_access_key_id=access_key or settings.object_storage_access_key,
            aws_secret_access_key=secret_key or settings.object_storage_secret_key,
        )
        self._ensure_bucket()

    def _ensure_bucket(self) -> None:
        existing = {b["Name"] for b in self._client.list_buckets().get("Buckets", [])}
        if self._bucket not in existing:
            self._client.create_bucket(Bucket=self._bucket)

    def put_snapshot(self, snapshot: DenseMapSnapshot) -> tuple[str, bool]:
        """Uploads a snapshot's point cloud (and mesh, if present).

        Returns (key_prefix, has_mesh) for the caller to persist alongside
        the timeline entry -- `has_mesh` records whether a mesh blob
        exists, since `mesh_from_point_cloud` legitimately returns None
        for sparse snapshots and there's nothing to fetch back for those.
        """
        key_prefix = f"snapshots/{snapshot.timestamp_s:.6f}"
        has_mesh = snapshot.mesh is not None
        with tempfile.TemporaryDirectory() as tmp_dir:
            cloud_path = Path(tmp_dir) / CLOUD_FILENAME
            o3d.io.write_point_cloud(cloud_path, snapshot.point_cloud)
            self._client.upload_file(
                str(cloud_path), self._bucket, f"{key_prefix}/{CLOUD_FILENAME}"
            )
            if snapshot.mesh is not None:
                mesh_path = Path(tmp_dir) / MESH_FILENAME
                o3d.io.write_triangle_mesh(mesh_path, snapshot.mesh)
                self._client.upload_file(
                    str(mesh_path), self._bucket, f"{key_prefix}/{MESH_FILENAME}"
                )
        return key_prefix, has_mesh

    def get_snapshot(self, timestamp_s: float, key_prefix: str, has_mesh: bool) -> DenseMapSnapshot:
        with tempfile.TemporaryDirectory() as tmp_dir:
            cloud_path = Path(tmp_dir) / CLOUD_FILENAME
            self._client.download_file(
                self._bucket, f"{key_prefix}/{CLOUD_FILENAME}", str(cloud_path)
            )
            cloud = o3d.io.read_point_cloud(cloud_path)
            mesh = None
            if has_mesh:
                mesh_path = Path(tmp_dir) / MESH_FILENAME
                self._client.download_file(
                    self._bucket, f"{key_prefix}/{MESH_FILENAME}", str(mesh_path)
                )
                mesh = o3d.io.read_triangle_mesh(mesh_path)
        return DenseMapSnapshot(timestamp_s=timestamp_s, point_cloud=cloud, mesh=mesh)
