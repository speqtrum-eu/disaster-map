"""Collaborative fusion of multiple per-stream SLAM agents into one map.

DVM-SLAM-style: each agent (one per drone/bodycam stream) shares keyframes
asynchronously; this module runs pose-graph optimization to merge them into
a single shared coordinate frame. Monocular SLAM has no absolute scale, so
every agent's trajectory is anchored/rescaled against its GPS+IMU telemetry
before fusion — two agents disagreeing on scale is the normal case, not an
error.

The pose-graph solve is backed by GTSAM, not g2o: its `GPSFactor`/
`PriorFactorPose3` map directly onto "anchor trajectories to GPS/IMU", and
its robust noise-model stack (Huber et al.) is a better ergonomic fit here
than replicating the same thing on top of g2o's Python bindings.

Scope limitation, by design: real cross-agent loop-closure detection --
recognizing that two different agents observed the same physical place from
visual similarity -- needs real multi-stream footage and native SLAM place
-recognition that doesn't exist yet (see docs/architecture.md, "Open
items"). What's built here is the factor-graph *structure*: each agent's
keyframes form an odometry chain, and keyframes near a GPS/IMU sample get a
`GPSFactor` pinning them into one shared frame. Distinct agents are only
tied together through that shared GPS frame, not through recognizing shared
geometry between them. A real cross-agent loop closure is just another
`BetweenFactorPose3` between two agents' keys -- it slots into the same
`graph` built below once real place-recognition exists -- but none is faked
here.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass

import gtsam
import numpy as np
from prometheus_client import Counter

from src.core.slam_agent import Keyframe, Pose

KEYFRAMES_FUSED_TOTAL = Counter(
    "disaster_map_keyframes_fused_total",
    "Keyframes handed to MapFusion for a stream's agent track.",
    ["stream_id"],
)

EARTH_RADIUS_M = 6_371_000.0
_ANCHOR_MATCH_WINDOW_S = 1.0  # max |dt| between a keyframe and the anchor pinning it
_GPS_SIGMA_M = 3.0  # consumer-grade GPS accuracy, isotropic on all 3 axes
_ODOMETRY_ROTATION_SIGMA_RAD = 0.05
_ODOMETRY_TRANSLATION_SIGMA_M = 0.1
_HUBER_K = 1.345  # standard choice: ~95% efficiency under Gaussian odometry noise
_WEAK_PRIOR_SIGMA = 1_000.0  # removes gauge freedom on an unanchored track without biasing it


@dataclass(frozen=True)
class GeoAnchor:
    """GPS/IMU sample used to fix an agent's otherwise-unscaled trajectory."""

    timestamp_s: float
    latitude: float
    longitude: float
    altitude_m: float
    heading_rad: float


@dataclass
class AgentTrack:
    stream_id: str
    keyframes: list[Keyframe]
    anchors: list[GeoAnchor]
    scale: float = 1.0  # resolved against anchors; 1.0 until anchored


def _haversine_distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    lat1_r, lat2_r = math.radians(lat1), math.radians(lat2)
    dlat = lat2_r - lat1_r
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1_r) * math.cos(lat2_r) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def _real_distance_m(a: GeoAnchor, b: GeoAnchor) -> float:
    horizontal = _haversine_distance_m(a.latitude, a.longitude, b.latitude, b.longitude)
    return math.hypot(horizontal, b.altitude_m - a.altitude_m)


def _unscaled_distance(a: Keyframe, b: Keyframe) -> float:
    ax, ay, az = a.pose.translation
    bx, by, bz = b.pose.translation
    return math.sqrt((bx - ax) ** 2 + (by - ay) ** 2 + (bz - az) ** 2)


def _nearest_keyframe(keyframes: list[Keyframe], timestamp_s: float) -> Keyframe:
    return min(keyframes, key=lambda kf: abs(kf.timestamp_s - timestamp_s))


def _nearest_anchor(anchors: list[GeoAnchor], timestamp_s: float) -> GeoAnchor:
    return min(anchors, key=lambda a: abs(a.timestamp_s - timestamp_s))


def _anchor_to_enu(anchor: GeoAnchor, origin: GeoAnchor) -> tuple[float, float, float]:
    """Flat-Earth tangent-plane projection around `origin`.

    Fine at the scale this operates over (a single operating area, not
    inter-city distances) -- see docs/architecture.md's local-ENU note under
    "Why NiceGUI". A proper geodetic projection would be unneeded complexity.
    """
    north = math.radians(anchor.latitude - origin.latitude) * EARTH_RADIUS_M
    east = (
        math.radians(anchor.longitude - origin.longitude)
        * EARTH_RADIUS_M
        * math.cos(math.radians(origin.latitude))
    )
    up = anchor.altitude_m - origin.altitude_m
    return (east, north, up)


def _to_gtsam_pose3(pose: Pose, scale: float) -> gtsam.Pose3:
    x, y, z, w = pose.quaternion
    rotation = gtsam.Rot3.Quaternion(w, x, y, z)
    tx, ty, tz = pose.translation
    return gtsam.Pose3(rotation, gtsam.Point3(tx * scale, ty * scale, tz * scale))


def _from_gtsam_pose3(timestamp_s: float, pose3: gtsam.Pose3) -> Pose:
    quat = pose3.rotation().toQuaternion()
    translation = pose3.translation()
    return Pose(
        timestamp_s=timestamp_s,
        translation=(float(translation[0]), float(translation[1]), float(translation[2])),
        quaternion=(float(quat.x()), float(quat.y()), float(quat.z()), float(quat.w())),
    )


def _pose_key(track_idx: int, keyframe_idx: int) -> int:
    return track_idx * 1_000_000 + keyframe_idx


class MapFusion:
    """Owns all active agent tracks and the shared map they fuse into."""

    def __init__(self) -> None:
        self._tracks: dict[str, AgentTrack] = {}

    def register_stream(self, stream_id: str) -> None:
        self._tracks[stream_id] = AgentTrack(stream_id=stream_id, keyframes=[], anchors=[])

    def ingest_keyframe(self, stream_id: str, keyframe: Keyframe) -> None:
        self._tracks[stream_id].keyframes.append(keyframe)
        KEYFRAMES_FUSED_TOTAL.labels(stream_id=stream_id).inc()

    def ingest_anchor(self, stream_id: str, anchor: GeoAnchor) -> None:
        track = self._tracks[stream_id]
        track.anchors.append(anchor)
        track.scale = self._resolve_scale(track)

    def _resolve_scale(self, track: AgentTrack) -> float:
        """Rescale the agent's unscaled trajectory against >=2 GPS anchors.

        Compares, for every pair of anchors, the agent's own displacement
        between the keyframes nearest each anchor's timestamp against the
        real-world displacement between the anchors (haversine for lat/lon,
        combined with the altitude delta into a 3D distance). With more than
        2 anchors this is a least-squares fit over every anchor pair rather
        than just the first pair, so additional anchors improve robustness
        instead of being ignored.
        """
        if len(track.anchors) < 2 or not track.keyframes:
            return track.scale

        unscaled_dists = []
        real_dists = []
        for anchor_a, anchor_b in itertools.combinations(track.anchors, 2):
            kf_a = _nearest_keyframe(track.keyframes, anchor_a.timestamp_s)
            kf_b = _nearest_keyframe(track.keyframes, anchor_b.timestamp_s)
            unscaled_dists.append(_unscaled_distance(kf_a, kf_b))
            real_dists.append(_real_distance_m(anchor_a, anchor_b))

        denominator = sum(u * u for u in unscaled_dists)
        if denominator == 0.0:
            return track.scale
        numerator = sum(u * r for u, r in zip(unscaled_dists, real_dists))
        return numerator / denominator

    def _anchor_origin(self) -> GeoAnchor | None:
        all_anchors = [anchor for track in self._tracks.values() for anchor in track.anchors]
        if not all_anchors:
            return None
        return min(all_anchors, key=lambda anchor: anchor.timestamp_s)

    def fused_keyframes(self) -> list[Keyframe]:
        """Merge all agents' keyframes into one shared frame via pose-graph optimization.

        Builds a GTSAM factor graph: each keyframe pose is a `gtsam.Pose3`
        node; consecutive keyframes within the same agent get a
        `BetweenFactorPose3` built from their relative pose, scaled by
        `AgentTrack.scale`; keyframes within `_ANCHOR_MATCH_WINDOW_S` of one
        of that agent's `GeoAnchor`s get a `GPSFactor` pinning their
        position in the shared ENU frame. See the module docstring for what
        this does and doesn't do across agents.
        """
        graph = gtsam.NonlinearFactorGraph()
        initial = gtsam.Values()

        origin = self._anchor_origin()
        odometry_noise = gtsam.noiseModel.Robust.Create(
            gtsam.noiseModel.mEstimator.Huber(_HUBER_K),
            gtsam.noiseModel.Diagonal.Sigmas(
                np.array([_ODOMETRY_ROTATION_SIGMA_RAD] * 3 + [_ODOMETRY_TRANSLATION_SIGMA_M] * 3)
            ),
        )
        gps_noise = gtsam.noiseModel.Isotropic.Sigma(3, _GPS_SIGMA_M)
        weak_prior_noise = gtsam.noiseModel.Isotropic.Sigma(6, _WEAK_PRIOR_SIGMA)

        track_order = list(self._tracks.items())
        keys_by_stream: dict[str, list[int]] = {}

        for track_idx, (stream_id, track) in enumerate(track_order):
            keys = [_pose_key(track_idx, i) for i in range(len(track.keyframes))]
            keys_by_stream[stream_id] = keys
            if not keys:
                continue

            gtsam_poses = [_to_gtsam_pose3(kf.pose, track.scale) for kf in track.keyframes]
            for i, (key, pose3) in enumerate(zip(keys, gtsam_poses)):
                initial.insert(key, pose3)
                if i > 0:
                    relative = gtsam_poses[i - 1].between(pose3)
                    graph.add(gtsam.BetweenFactorPose3(keys[i - 1], key, relative, odometry_noise))

            # Pose graphs have 6-DOF gauge freedom with odometry factors alone;
            # this keeps the graph well-posed even for a track with no anchors,
            # without pulling anchored tracks away from their GPS fix.
            graph.add(gtsam.PriorFactorPose3(keys[0], gtsam_poses[0], weak_prior_noise))

            if origin is not None and track.anchors:
                for key, kf in zip(keys, track.keyframes):
                    anchor = _nearest_anchor(track.anchors, kf.timestamp_s)
                    if abs(anchor.timestamp_s - kf.timestamp_s) <= _ANCHOR_MATCH_WINDOW_S:
                        east, north, up = _anchor_to_enu(anchor, origin)
                        graph.add(gtsam.GPSFactor(key, np.array([east, north, up]), gps_noise))

        if graph.size() == 0:
            return [kf for track in self._tracks.values() for kf in track.keyframes]

        params = gtsam.LevenbergMarquardtParams()
        result = gtsam.LevenbergMarquardtOptimizer(graph, initial, params).optimize()

        fused: list[Keyframe] = []
        for stream_id, track in track_order:
            for key, kf in zip(keys_by_stream[stream_id], track.keyframes):
                optimized_pose = _from_gtsam_pose3(kf.timestamp_s, result.atPose3(key))
                fused.append(
                    Keyframe(
                        timestamp_s=kf.timestamp_s,
                        pose=optimized_pose,
                        map_points=kf.map_points,
                        frame_path=kf.frame_path,
                    )
                )
        return fused
