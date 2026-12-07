"""Same `.record()`/`.at()`/`.latest()` sequence against both
TimelineStore implementations, asserting identical behavior -- this is
what actually proves the two backends share an interface, not just the
`TimelineStoreProtocol` declaration in timeline_store.py.

The in-memory backend needs nothing and always runs. The Postgres+MinIO
backend needs real containers (testcontainers), so it's skipped wherever
Docker isn't reachable -- see tests/integration/docker_support.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import numpy as np
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from src.core.slam_agent import Keyframe, Pose
from src.data_pipeline import models
from src.data_pipeline.reconstruct import DenseMapSnapshot
from src.data_pipeline.timeline_store import (
    PostgresTimelineStore,
    TimelineStore,
    TimelineStoreProtocol,
)
from tests.integration.docker_support import (
    docker_daemon_available,
    minio_blob_store,
    minio_container,
)

DOCKER_AVAILABLE = docker_daemon_available()


def _keyframe(t: float) -> Keyframe:
    return Keyframe(
        timestamp_s=t,
        pose=Pose(timestamp_s=t, translation=(t, 0.0, 0.0), quaternion=(0.0, 0.0, 0.0, 1.0)),
        map_points=[(t, t, t)],
    )


def _points(snapshot: DenseMapSnapshot) -> list[tuple[float, float, float]]:
    return sorted(
        (float(p[0]), float(p[1]), float(p[2]))
        for p in np.asarray(snapshot.point_cloud.points, dtype=np.float64)
    )


def _flat(points: list[tuple[float, float, float]]) -> list[float]:
    # pytest>=9's approx() no longer compares nested sequences (a list of
    # tuples); flattening keeps the comparison exact (same order, since
    # _points already sorts) while staying inside what approx supports.
    return [coord for point in points for coord in point]


def _assert_shared_sequence(store: TimelineStoreProtocol) -> None:
    """The exact same calls, run against whichever backend is passed in."""
    assert store.at(0.0) is None
    assert store.latest() is None

    store.record(0.0, [_keyframe(0.0)])
    store.record(2.0, [_keyframe(2.0)])
    store.record(6.0, [_keyframe(6.0)])
    store.record(7.0, [_keyframe(7.0)])

    snap0 = store.at(0.0)
    assert snap0 is not None
    assert _flat(_points(snap0)) == pytest.approx(_flat([(0.0, 0.0, 0.0)]))

    snap2 = store.at(2.0)
    assert snap2 is not None
    assert _flat(_points(snap2)) == pytest.approx(_flat([(2.0, 2.0, 2.0)]))

    snap6 = store.at(6.0)
    assert snap6 is not None
    assert _flat(_points(snap6)) == pytest.approx(_flat([(2.0, 2.0, 2.0), (6.0, 6.0, 6.0)]))

    snap7 = store.at(7.0)
    assert snap7 is not None
    assert _flat(_points(snap7)) == pytest.approx(_flat([(7.0, 7.0, 7.0)]))

    latest = store.latest()
    assert latest is not None
    assert latest.timestamp_s == pytest.approx(snap7.timestamp_s)
    assert _flat(_points(latest)) == pytest.approx(_flat(_points(snap7)))

    assert store.at(-1.0) is None


@pytest.fixture
def memory_timeline_store() -> TimelineStoreProtocol:
    return TimelineStore(snapshot_interval_s=5.0)


@pytest.fixture
def postgres_timeline_store() -> Iterator[TimelineStoreProtocol]:
    if not DOCKER_AVAILABLE:
        pytest.skip("docker not available")

    # Imported lazily: only needed (and only installed as a dev
    # dependency) when this fixture actually runs.
    from testcontainers.community.postgres import PostgresContainer

    with PostgresContainer("postgis/postgis:16-3.4", driver="asyncpg") as postgres:
        database_url = postgres.get_connection_url()
        asyncio.run(models.create_all(create_async_engine(database_url)))
        with minio_container() as minio:
            blob_store = minio_blob_store(minio, bucket="test-timeline-snapshots")
            yield PostgresTimelineStore(
                database_url=database_url, snapshot_interval_s=5.0, blob_store=blob_store
            )


@pytest.mark.parametrize("fixture_name", ["memory_timeline_store", "postgres_timeline_store"])
def test_record_at_latest_sequence_matches_across_backends(
    fixture_name: str, request: pytest.FixtureRequest
) -> None:
    store = request.getfixturevalue(fixture_name)
    _assert_shared_sequence(store)
