"""SQLAlchemy models for the Postgres/PostGIS-backed timeline store.

Normalizes what the in-memory TimelineStore (src/data_pipeline/
timeline_store.py) keeps as plain dataclasses in a list:

- `StreamRow` -- one row per registered stream (src/streaming/api.py).
- `KeyframeRow` -- one row per Keyframe ever passed to `.record()`, with
  its pose columns and a PostGIS `MULTIPOINTZ` geometry for `map_points`
  (per docs/architecture.md's "Data formats" table: Postgres+PostGIS is
  specifically for geospatial queries / joins against GPS+IMU telemetry,
  not just as a generic row store).
- `TimelineEntryRow` -- one row per `.record()` call, mirroring
  `TimelineEntry`: either a full snapshot (blob key into object storage)
  or a delta pointing at the keyframes recorded in that call.

`stream_id` on `KeyframeRow` is nullable: `TimelineStore.record()` only
ever sees already-fused `Keyframe`s (src/core/fusion.py merges per-stream
agents before the timeline sees anything), so the originating stream
isn't recoverable here without changing `Keyframe` itself, which is out
of scope for this change.
"""

from __future__ import annotations

from typing import Any

from geoalchemy2 import Geometry
from sqlalchemy import Boolean, Float, ForeignKey, String, text
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class StreamRow(Base):
    __tablename__ = "streams"

    stream_id: Mapped[str] = mapped_column(String, primary_key=True)


class KeyframeRow(Base):
    __tablename__ = "keyframes"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    stream_id: Mapped[str | None] = mapped_column(
        ForeignKey("streams.stream_id"), nullable=True, index=True
    )
    timeline_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("timeline_entries.id"), nullable=True, index=True
    )
    timestamp_s: Mapped[float] = mapped_column(Float, index=True)
    translation_x: Mapped[float] = mapped_column(Float)
    translation_y: Mapped[float] = mapped_column(Float)
    translation_z: Mapped[float] = mapped_column(Float)
    quaternion_x: Mapped[float] = mapped_column(Float)
    quaternion_y: Mapped[float] = mapped_column(Float)
    quaternion_z: Mapped[float] = mapped_column(Float)
    quaternion_w: Mapped[float] = mapped_column(Float)
    # Mapped[Any]: the Python-side value differs by direction (a WKT str
    # going in via ST_GeomFromEWKT, a WKBElement coming out of a plain
    # ORM load) -- callers read it back out through ST_AsText instead,
    # see timeline_store.py's _wkt_to_points.
    map_points: Mapped[Any] = mapped_column(Geometry(geometry_type="MULTIPOINTZ", dimension=3))

    timeline_entry: Mapped[TimelineEntryRow | None] = relationship(back_populates="keyframes")


class TimelineEntryRow(Base):
    __tablename__ = "timeline_entries"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    timestamp_s: Mapped[float] = mapped_column(Float, unique=True, index=True)
    is_snapshot: Mapped[bool] = mapped_column(Boolean, default=False)
    # Set only when is_snapshot: the object-storage key prefix under which
    # the dense point cloud (+ optional mesh) blob lives -- see
    # blob_store.py. Deltas replay keyframes instead of owning a blob.
    snapshot_blob_key: Mapped[str | None] = mapped_column(String, nullable=True)
    snapshot_has_mesh: Mapped[bool] = mapped_column(Boolean, default=False)

    keyframes: Mapped[list[KeyframeRow]] = relationship(back_populates="timeline_entry")


async def create_all(engine: AsyncEngine) -> None:
    """Creates the schema directly from the models, bypassing Alembic.

    Used by tests that want an isolated, disposable schema without
    running migrations; real deployments go through alembic/ instead.
    PostGIS must be enabled before the geometry column's DDL runs.
    """
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
        await conn.run_sync(Base.metadata.create_all)
