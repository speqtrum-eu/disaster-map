"""Time-indexed map history: the thing that makes the viewer scrubbable.

Stores periodic full DenseMapSnapshots plus the keyframe deltas between
them, so "what did the map look like at time T" can be answered by taking
the last snapshot at or before T and replaying deltas up to T — without
re-running reconstruction over the full history on every scrub.

Two implementations share the same public surface (`.record()`, `.at()`,
`.latest()`, per `TimelineStoreProtocol` below) so callers like
src/streaming/api.py and src/streaming/viewer.py don't care which backend
they're holding:

- `TimelineStore`: in-memory + append-only. Still the right choice for
  tests/dev without a database — kept as-is.
- `PostgresTimelineStore`: durable. The timeline index (entries +
  keyframes, with `map_points` as a PostGIS geometry) lives in Postgres;
  snapshot point-cloud/mesh blobs live in MinIO via blob_store.BlobStore.
"""

from __future__ import annotations

import asyncio
import bisect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol, TypeVar

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from src.core.slam_agent import Keyframe, Pose
from src.data_pipeline.blob_store import BlobStore
from src.data_pipeline.models import KeyframeRow, TimelineEntryRow
from src.data_pipeline.reconstruct import DenseMapSnapshot, build_snapshot

_T = TypeVar("_T")


class TimelineStoreProtocol(Protocol):
    """What src/streaming/api.py and viewer.py actually depend on."""

    def record(self, timestamp_s: float, keyframes: list[Keyframe]) -> None: ...

    def at(self, timestamp_s: float) -> DenseMapSnapshot | None: ...

    def latest(self) -> DenseMapSnapshot | None: ...


@dataclass
class TimelineEntry:
    timestamp_s: float
    snapshot: DenseMapSnapshot | None  # full snapshot, or None for a delta-only entry
    delta_keyframes: list[Keyframe] = field(default_factory=list)


class TimelineStore:
    def __init__(self, snapshot_interval_s: float = 10.0) -> None:
        self._snapshot_interval_s = snapshot_interval_s
        self._entries: list[TimelineEntry] = []
        self._last_snapshot_at: float | None = None
        self._pending_keyframes: list[Keyframe] = []

    def record(self, timestamp_s: float, keyframes: list[Keyframe]) -> None:
        self._pending_keyframes.extend(keyframes)

        due_for_snapshot = (
            self._last_snapshot_at is None
            or timestamp_s - self._last_snapshot_at >= self._snapshot_interval_s
        )
        if due_for_snapshot:
            snapshot = build_snapshot(timestamp_s, self._pending_keyframes)
            self._entries.append(TimelineEntry(timestamp_s=timestamp_s, snapshot=snapshot))
            self._last_snapshot_at = timestamp_s
            self._pending_keyframes = []
        else:
            self._entries.append(
                TimelineEntry(timestamp_s=timestamp_s, snapshot=None, delta_keyframes=keyframes)
            )

    def at(self, timestamp_s: float) -> DenseMapSnapshot | None:
        """Map state at or before `timestamp_s`.

        Finds the latest snapshot at/before T, then replays deltas up to T
        on top of it. Reconstruction (TSDF/Poisson) only reruns on the
        delta-sized tail, not the whole history.
        """
        times = [e.timestamp_s for e in self._entries]
        idx = bisect.bisect_right(times, timestamp_s) - 1
        if idx < 0:
            return None

        snapshot_idx = idx
        while snapshot_idx >= 0 and self._entries[snapshot_idx].snapshot is None:
            snapshot_idx -= 1
        if snapshot_idx < 0:
            return None

        pending: list[Keyframe] = []
        for entry in self._entries[snapshot_idx + 1 : idx + 1]:
            pending.extend(entry.delta_keyframes)
        if not pending:
            return self._entries[snapshot_idx].snapshot

        return build_snapshot(timestamp_s, pending)

    def latest(self) -> DenseMapSnapshot | None:
        if not self._entries:
            return None
        return self.at(self._entries[-1].timestamp_s)


def _points_to_multipoint_z_wkt(points: list[tuple[float, float, float]]) -> str:
    if not points:
        return "MULTIPOINT Z EMPTY"
    coords = ", ".join(f"{x} {y} {z}" for x, y, z in points)
    return f"MULTIPOINT Z ({coords})"


def _multipoint_z_wkt_to_points(wkt: str) -> list[tuple[float, float, float]]:
    """Inverse of `_points_to_multipoint_z_wkt`, reading ST_AsText's output.

    PostGIS renders MULTIPOINT either as "MULTIPOINT Z (x y z, ...)" or
    "MULTIPOINT Z ((x y z), ...)" depending on version -- stripping stray
    parens per coordinate group handles both.
    """
    wkt = wkt.strip()
    if wkt.upper().endswith("EMPTY"):
        return []
    inner = wkt[wkt.index("(") + 1 : wkt.rindex(")")]
    points = []
    for group in inner.split(","):
        x, y, z = (float(v) for v in group.strip().strip("()").split())
        points.append((x, y, z))
    return points


_KeyframeRow = tuple[float, float, float, float, float, float, float, float, str]


def _row_to_keyframe(row: _KeyframeRow) -> Keyframe:
    timestamp_s, tx, ty, tz, qx, qy, qz, qw, map_points_wkt = row
    pose = Pose(timestamp_s=timestamp_s, translation=(tx, ty, tz), quaternion=(qx, qy, qz, qw))
    return Keyframe(
        timestamp_s=timestamp_s, pose=pose, map_points=_multipoint_z_wkt_to_points(map_points_wkt)
    )


_KEYFRAME_COLUMNS = (
    KeyframeRow.timestamp_s,
    KeyframeRow.translation_x,
    KeyframeRow.translation_y,
    KeyframeRow.translation_z,
    KeyframeRow.quaternion_x,
    KeyframeRow.quaternion_y,
    KeyframeRow.quaternion_z,
    KeyframeRow.quaternion_w,
    func.ST_AsText(KeyframeRow.map_points),
)


class PostgresTimelineStore:
    """Postgres+PostGIS index, MinIO-backed snapshot blobs.

    Each public method opens its own AsyncEngine for the duration of the
    call via `asyncio.run`: asyncpg connections are bound to the event
    loop that created them, and `asyncio.run` tears its loop down when it
    returns, so a pooled, long-lived engine can't be reused across calls
    without that loop still being alive. Call frequency here is bounded by
    `snapshot_interval_s` (default 10s) and viewer polling (1s), so a
    fresh connection per call is the correct trade -- not a hot path.
    """

    def __init__(
        self,
        database_url: str,
        snapshot_interval_s: float = 10.0,
        blob_store: BlobStore | None = None,
    ) -> None:
        self._database_url = database_url
        self._snapshot_interval_s = snapshot_interval_s
        self._blob_store = blob_store or BlobStore()

    def _run(self, work: Callable[[AsyncSession], Awaitable[_T]]) -> _T:
        async def runner() -> _T:
            engine = create_async_engine(self._database_url)
            try:
                async with AsyncSession(engine) as session:
                    result = await work(session)
                    await session.commit()
                    return result
            finally:
                await engine.dispose()

        return asyncio.run(runner())

    def record(self, timestamp_s: float, keyframes: list[Keyframe]) -> None:
        self._run(lambda session: self._record(session, timestamp_s, keyframes))

    async def _record(
        self, session: AsyncSession, timestamp_s: float, keyframes: list[Keyframe]
    ) -> None:
        last_snapshot_at = await session.scalar(
            select(TimelineEntryRow.timestamp_s)
            .where(TimelineEntryRow.is_snapshot.is_(True))
            .order_by(TimelineEntryRow.timestamp_s.desc())
            .limit(1)
        )
        due_for_snapshot = (
            last_snapshot_at is None or timestamp_s - last_snapshot_at >= self._snapshot_interval_s
        )

        if due_for_snapshot:
            pending = await self._load_delta_keyframes(session, after_ts=last_snapshot_at)
            pending.extend(keyframes)
            snapshot = build_snapshot(timestamp_s, pending)
            blob_key, has_mesh = self._blob_store.put_snapshot(snapshot)
            entry = TimelineEntryRow(
                timestamp_s=timestamp_s,
                is_snapshot=True,
                snapshot_blob_key=blob_key,
                snapshot_has_mesh=has_mesh,
            )
        else:
            entry = TimelineEntryRow(timestamp_s=timestamp_s, is_snapshot=False)

        session.add(entry)
        await session.flush()  # assigns entry.id for the keyframe rows below

        for keyframe in keyframes:
            session.add(
                KeyframeRow(
                    timeline_entry_id=entry.id,
                    timestamp_s=keyframe.timestamp_s,
                    translation_x=keyframe.pose.translation[0],
                    translation_y=keyframe.pose.translation[1],
                    translation_z=keyframe.pose.translation[2],
                    quaternion_x=keyframe.pose.quaternion[0],
                    quaternion_y=keyframe.pose.quaternion[1],
                    quaternion_z=keyframe.pose.quaternion[2],
                    quaternion_w=keyframe.pose.quaternion[3],
                    map_points=_points_to_multipoint_z_wkt(keyframe.map_points),
                )
            )

    async def _load_delta_keyframes(
        self,
        session: AsyncSession,
        after_ts: float | None,
        upto_ts: float | None = None,
    ) -> list[Keyframe]:
        """Keyframes belonging to delta (non-snapshot) entries, ordered.

        `after_ts` excludes entries at/before the preceding snapshot,
        `upto_ts` (inclusive) bounds a historical `.at()` lookup -- both
        None reproduces TimelineStore's own "everything since the last
        snapshot" pending set.
        """
        stmt = (
            select(*_KEYFRAME_COLUMNS)
            .join(TimelineEntryRow, KeyframeRow.timeline_entry_id == TimelineEntryRow.id)
            .where(TimelineEntryRow.is_snapshot.is_(False))
        )
        if after_ts is not None:
            stmt = stmt.where(TimelineEntryRow.timestamp_s > after_ts)
        if upto_ts is not None:
            stmt = stmt.where(TimelineEntryRow.timestamp_s <= upto_ts)
        stmt = stmt.order_by(KeyframeRow.id)
        rows = (await session.execute(stmt)).all()
        return [_row_to_keyframe(tuple(row)) for row in rows]  # type: ignore[arg-type]

    def at(self, timestamp_s: float) -> DenseMapSnapshot | None:
        return self._run(lambda session: self._at(session, timestamp_s))

    async def _at(self, session: AsyncSession, timestamp_s: float) -> DenseMapSnapshot | None:
        idx_entry = await session.scalar(
            select(TimelineEntryRow)
            .where(TimelineEntryRow.timestamp_s <= timestamp_s)
            .order_by(TimelineEntryRow.timestamp_s.desc())
            .limit(1)
        )
        if idx_entry is None:
            return None

        snapshot_entry = await session.scalar(
            select(TimelineEntryRow)
            .where(
                TimelineEntryRow.is_snapshot.is_(True),
                TimelineEntryRow.timestamp_s <= idx_entry.timestamp_s,
            )
            .order_by(TimelineEntryRow.timestamp_s.desc())
            .limit(1)
        )
        if snapshot_entry is None:
            return None

        if idx_entry.id == snapshot_entry.id:
            assert (
                snapshot_entry.snapshot_blob_key is not None
            )  # nosec B101 -- is_snapshot implies it
            return self._blob_store.get_snapshot(
                snapshot_entry.timestamp_s,
                snapshot_entry.snapshot_blob_key,
                snapshot_entry.snapshot_has_mesh,
            )

        pending = await self._load_delta_keyframes(
            session, after_ts=snapshot_entry.timestamp_s, upto_ts=idx_entry.timestamp_s
        )
        if not pending:
            assert snapshot_entry.snapshot_blob_key is not None  # nosec B101
            return self._blob_store.get_snapshot(
                snapshot_entry.timestamp_s,
                snapshot_entry.snapshot_blob_key,
                snapshot_entry.snapshot_has_mesh,
            )

        return build_snapshot(timestamp_s, pending)

    def latest(self) -> DenseMapSnapshot | None:
        return self._run(self._latest)

    async def _latest(self, session: AsyncSession) -> DenseMapSnapshot | None:
        last_timestamp_s = await session.scalar(
            select(TimelineEntryRow.timestamp_s)
            .order_by(TimelineEntryRow.timestamp_s.desc())
            .limit(1)
        )
        if last_timestamp_s is None:
            return None
        return await self._at(session, last_timestamp_s)
