"""Convert a DenseMapSnapshot into web-streamable tiles.

Primary target is OGC 3D Tiles (what CesiumJS consumes natively, supports
time-dynamic point clouds). Potree's octree format is kept as a fallback
export for tooling that doesn't speak 3D Tiles yet.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import open3d as o3d

from src.data_pipeline.reconstruct import DenseMapSnapshot
from src.utils.logging import get_logger

logger = get_logger(__name__)


def export_3d_tiles(snapshot: DenseMapSnapshot, output_dir: Path) -> Path:
    """Write a minimal single-tile 3D Tiles tileset for one snapshot.

    Real deployments will want octree-partitioned, LOD'd tiles once point
    counts get large (see Potree's PotreeConverter approach for the
    partitioning scheme to port). This writes one unpartitioned tile, which
    is enough to validate the ingest → viewer path end to end.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    points = np.asarray(snapshot.point_cloud.points, dtype=np.float32)

    pnts_path = output_dir / "points.pnts"
    _write_pnts(points, pnts_path)

    tileset = {
        "asset": {"version": "1.0"},
        "geometricError": 500,
        "root": {
            "boundingVolume": {"box": _bounding_box(points)},
            "geometricError": 100,
            "refine": "ADD",
            "content": {"uri": pnts_path.name},
        },
    }
    tileset_path = output_dir / "tileset.json"
    tileset_path.write_text(json.dumps(tileset, indent=2))
    logger.info("wrote 3D Tiles tileset for t=%.2f to %s", snapshot.timestamp_s, output_dir)
    return tileset_path


def _bounding_box(points: np.ndarray) -> list[float]:
    if points.size == 0:
        return [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
    center: np.ndarray = points.mean(axis=0)
    half_range = (points.max(axis=0) - points.min(axis=0)) / 2.0 + 1e-3
    return [
        *(float(c) for c in center),
        float(half_range[0]),
        0.0,
        0.0,
        0.0,
        float(half_range[1]),
        0.0,
        0.0,
        0.0,
        float(half_range[2]),
    ]


def _write_pnts(points: np.ndarray, path: Path) -> None:
    """Minimal .pnts (3D Tiles point-cloud tile format) writer, positions only."""
    feature_table = {"POINTS_LENGTH": int(points.shape[0]), "POSITION": {"byteOffset": 0}}
    feature_table_json = json.dumps(feature_table).encode("utf-8")
    feature_table_json += b" " * ((8 - len(feature_table_json) % 8) % 8)  # 8-byte align

    body = points.astype("<f4").tobytes()

    header_len = 28
    byte_length = header_len + len(feature_table_json) + len(body)

    with path.open("wb") as f:
        f.write(b"pnts")
        f.write((1).to_bytes(4, "little"))  # version
        f.write(byte_length.to_bytes(4, "little"))
        f.write(len(feature_table_json).to_bytes(4, "little"))
        f.write(len(body).to_bytes(4, "little"))
        f.write((0).to_bytes(4, "little"))  # batch table JSON byte length
        f.write((0).to_bytes(4, "little"))  # batch table binary byte length
        f.write(feature_table_json)
        f.write(body)


def export_potree(snapshot: DenseMapSnapshot, output_dir: Path) -> Path:
    """Fallback export: plain .ply, to be run through PotreeConverter externally."""
    output_dir.mkdir(parents=True, exist_ok=True)
    ply_path = output_dir / f"snapshot_{snapshot.timestamp_s:.2f}.ply"
    o3d.io.write_point_cloud(ply_path, snapshot.point_cloud)
    return ply_path
