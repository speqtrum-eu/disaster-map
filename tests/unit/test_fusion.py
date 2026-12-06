import math

from src.core.fusion import EARTH_RADIUS_M, GeoAnchor, MapFusion
from src.core.slam_agent import Keyframe, Pose

_IDENTITY_QUATERNION = (0.0, 0.0, 0.0, 1.0)


def _latlon_offset(lat0: float, lon0: float, east_m: float, north_m: float) -> tuple[float, float]:
    """Inverse of fusion.py's flat-Earth ENU projection, used to build
    synthetic GPS anchors from a known local displacement. Independent of
    `fusion._anchor_to_enu` in form (this inverts the projection rather than
    reusing it), so it doesn't just check the implementation against itself.
    """
    lat = lat0 + math.degrees(north_m / EARTH_RADIUS_M)
    lon = lon0 + math.degrees(east_m / (EARTH_RADIUS_M * math.cos(math.radians(lat0))))
    return lat, lon


def _keyframe(t: float) -> Keyframe:
    return Keyframe(
        timestamp_s=t,
        pose=Pose(timestamp_s=t, translation=(t, 0.0, 0.0), quaternion=(0.0, 0.0, 0.0, 1.0)),
        map_points=[(t, 0.0, 0.0)],
    )


def test_register_and_ingest_keyframes_per_stream() -> None:
    fusion = MapFusion()
    fusion.register_stream("drone-1")
    fusion.register_stream("bodycam-1")

    fusion.ingest_keyframe("drone-1", _keyframe(1.0))
    fusion.ingest_keyframe("bodycam-1", _keyframe(1.0))
    fusion.ingest_keyframe("drone-1", _keyframe(2.0))

    fused = fusion.fused_keyframes()
    assert len(fused) == 3


def test_ingest_anchor_requires_two_to_resolve_scale() -> None:
    fusion = MapFusion()
    fusion.register_stream("drone-1")

    fusion.ingest_anchor(
        "drone-1",
        GeoAnchor(timestamp_s=1.0, latitude=0.0, longitude=0.0, altitude_m=0.0, heading_rad=0.0),
    )
    track = fusion._tracks["drone-1"]
    assert track.scale == 1.0
    assert len(track.anchors) == 1


def test_resolve_scale_recovers_known_scale_from_straight_line() -> None:
    lat0, lon0, alt0 = 37.7749, -122.4194, 15.0
    true_scale = 4.0
    east_per_s, north_per_s, up_per_s = 1.2, 0.9, 0.3

    fusion = MapFusion()
    fusion.register_stream("drone-1")

    for i in range(10):
        east, north, up = east_per_s * i, north_per_s * i, up_per_s * i
        unscaled = (east / true_scale, north / true_scale, up / true_scale)
        fusion.ingest_keyframe(
            "drone-1",
            Keyframe(
                timestamp_s=float(i),
                pose=Pose(
                    timestamp_s=float(i), translation=unscaled, quaternion=_IDENTITY_QUATERNION
                ),
                map_points=[],
            ),
        )

    for i in (0, 3, 6, 9):
        east, north, up = east_per_s * i, north_per_s * i, up_per_s * i
        lat, lon = _latlon_offset(lat0, lon0, east, north)
        fusion.ingest_anchor(
            "drone-1",
            GeoAnchor(
                timestamp_s=float(i),
                latitude=lat,
                longitude=lon,
                altitude_m=alt0 + up,
                heading_rad=0.0,
            ),
        )

    resolved_scale = fusion._tracks["drone-1"].scale
    assert abs(resolved_scale - true_scale) / true_scale < 0.05


def test_fused_keyframes_merges_two_agents_into_shared_gps_frame() -> None:
    lat0, lon0, alt0 = 37.7749, -122.4194, 15.0

    scale_a, east_per_s_a = 2.5, 2.0
    scale_b, north_offset_b, north_per_s_b = 6.0, 5.0, 1.5

    fusion = MapFusion()
    fusion.register_stream("drone-1")
    fusion.register_stream("bodycam-1")

    expected_world: dict[str, list[tuple[float, float, float]]] = {"drone-1": [], "bodycam-1": []}

    for i in range(10):
        t = float(i)
        east = east_per_s_a * i
        expected_world["drone-1"].append((east, 0.0, 0.0))
        fusion.ingest_keyframe(
            "drone-1",
            Keyframe(
                timestamp_s=t,
                pose=Pose(
                    timestamp_s=t,
                    translation=(east / scale_a, 0.0, 0.0),
                    quaternion=_IDENTITY_QUATERNION,
                ),
                map_points=[],
            ),
        )
    for i in (0, 3, 6, 9):
        east = east_per_s_a * i
        lat, lon = _latlon_offset(lat0, lon0, east, 0.0)
        fusion.ingest_anchor(
            "drone-1",
            GeoAnchor(
                timestamp_s=float(i), latitude=lat, longitude=lon, altitude_m=alt0, heading_rad=0.0
            ),
        )

    for i in range(10):
        t = 0.5 + i
        north = north_offset_b + north_per_s_b * i
        expected_world["bodycam-1"].append((0.0, north, 0.0))
        fusion.ingest_keyframe(
            "bodycam-1",
            Keyframe(
                timestamp_s=t,
                pose=Pose(
                    timestamp_s=t,
                    translation=(0.0, north / scale_b, 0.0),
                    quaternion=_IDENTITY_QUATERNION,
                ),
                map_points=[],
            ),
        )
    for i in (0, 3, 6, 9):
        t = 0.5 + i
        north = north_offset_b + north_per_s_b * i
        lat, lon = _latlon_offset(lat0, lon0, 0.0, north)
        fusion.ingest_anchor(
            "bodycam-1",
            GeoAnchor(timestamp_s=t, latitude=lat, longitude=lon, altitude_m=alt0, heading_rad=0.0),
        )

    assert abs(fusion._tracks["drone-1"].scale - scale_a) / scale_a < 0.05
    assert abs(fusion._tracks["bodycam-1"].scale - scale_b) / scale_b < 0.05

    fused = fusion.fused_keyframes()
    assert len(fused) == 20

    fused_by_stream = {"drone-1": fused[:10], "bodycam-1": fused[10:]}
    for stream_id, keyframes in fused_by_stream.items():
        for kf, (east, north, up) in zip(keyframes, expected_world[stream_id]):
            tx, ty, tz = kf.pose.translation
            assert math.isclose(tx, east, abs_tol=0.1)
            assert math.isclose(ty, north, abs_tol=0.1)
            assert math.isclose(tz, up, abs_tol=0.1)
