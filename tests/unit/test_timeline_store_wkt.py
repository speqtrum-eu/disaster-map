"""Unit coverage for PostgresTimelineStore's WKT <-> point-list helpers --
no DB needed, these are plain string munging around what PostGIS's
ST_GeomFromEWKT/ST_AsText expect and return for a MULTIPOINT Z geometry.
"""

from __future__ import annotations

from src.data_pipeline.timeline_store import (
    _multipoint_z_wkt_to_points,
    _points_to_multipoint_z_wkt,
)


def test_empty_points_round_trip() -> None:
    wkt = _points_to_multipoint_z_wkt([])
    assert wkt == "MULTIPOINT Z EMPTY"
    assert _multipoint_z_wkt_to_points(wkt) == []


def test_points_round_trip() -> None:
    points = [(1.0, 2.0, 3.0), (-4.5, 5.5, -6.5)]
    wkt = _points_to_multipoint_z_wkt(points)
    assert _multipoint_z_wkt_to_points(wkt) == points


def test_parses_postgis_per_point_parenthesized_form() -> None:
    """Newer PostGIS renders ST_AsText(MULTIPOINT) with one paren group
    per point; the parser must handle this form too, not just the flat
    one `_points_to_multipoint_z_wkt` itself produces."""
    wkt = "MULTIPOINT Z ((1 2 3),(4 5 6))"
    assert _multipoint_z_wkt_to_points(wkt) == [(1.0, 2.0, 3.0), (4.0, 5.0, 6.0)]
