"""FastAPI app: REST for stream registration + historical timeline queries,
plus the NiceGUI browser viewer mounted at /viewer (src/streaming/viewer.py).

/tiles serves exported OGC 3D Tiles (src/visualization/tiling.py) for
interop with external GIS tooling (QGIS, Cesium, Potree) -- the in-process
/viewer page reads DenseMapSnapshots directly and doesn't go through tiles.
"""

from __future__ import annotations

import threading
from pathlib import Path

from fastapi import Depends, FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from nicegui import ui
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest, make_asgi_app
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from src.core.fusion import MapFusion
from src.data_pipeline.orchestrator import run_stream_pipeline
from src.data_pipeline.timeline_store import TimelineStore
from src.streaming.auth import require_api_key
from src.streaming.schemas import StreamRegistration, TileRef
from src.streaming.viewer import register_viewer
from src.utils.config import settings
from src.utils.logging import get_logger

logger = get_logger(__name__)

app = FastAPI(title="disaster-map")

# Only POST /streams is rate-limited (see register_stream below); GET
# /timeline/* and /viewer are read-only/unauthenticated and left alone.
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter
# slowapi's own internal registration of this same handler needs the same
# ignore below: the handler is typed against RateLimitExceeded specifically,
# narrower than add_exception_handler's declared Exception parameter.
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]

fusion = MapFusion()
timeline = TimelineStore(snapshot_interval_s=settings.timeline_snapshot_interval_s)

TILES_DIR = Path("data/tiles")
TILES_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/tiles", StaticFiles(directory=TILES_DIR), name="tiles")
app.mount("/metrics", make_asgi_app())


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    # A bare GET /metrics (no trailing slash) doesn't actually reach the
    # Mount above: Starlette's Mount only matches "/metrics/..." and
    # normally falls back to a redirect for the bare path, but that
    # fallback only fires if nothing else claims a full match first --
    # and NiceGUI's own catch-all mount at "/" (registered last, below)
    # does claim one, for literally any unmatched path, before that
    # redirect logic ever runs. This plain route is matched exactly and
    # short-circuits ahead of that catch-all, the same way /streams and
    # /timeline/* already do, so scrapers hitting the literal "/metrics"
    # path Prometheus expects actually get served.
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# Tracks streams whose ingestion pipeline is already running, so a repeat
# POST /streams for the same stream_id doesn't spawn a second one.
_running_streams: set[str] = set()


def _stream_registration_rate_limit() -> str:
    # a callable (re-evaluated per request) rather than a plain string so
    # settings.stream_registration_rate_limit can be overridden at runtime,
    # e.g. in tests -- slowapi supports either.
    return settings.stream_registration_rate_limit


@app.post("/streams")
@limiter.limit(_stream_registration_rate_limit)
def register_stream(
    request: Request,
    registration: StreamRegistration,
    _api_key: None = Depends(require_api_key),
) -> dict[str, str]:
    if registration.stream_id not in _running_streams:
        fusion.register_stream(registration.stream_id)
        _running_streams.add(registration.stream_id)
        # run_stream_pipeline blocks on ffmpeg + the SLAM/fusion loop for as
        # long as the source streams -- a plain daemon thread keeps it off
        # the request/response path (and off the event loop) without tying
        # its lifetime to any one request's async context.
        threading.Thread(
            target=run_stream_pipeline,
            args=(registration.stream_id, registration.url, fusion, timeline),
            daemon=True,
        ).start()

    logger.info("registered stream %s (%s)", registration.stream_id, registration.url)
    return {"status": "registered", "stream_id": registration.stream_id}


@app.get("/timeline/at/{timestamp_s}")
def timeline_at(timestamp_s: float) -> TileRef | None:
    snapshot = timeline.at(timestamp_s)
    if snapshot is None:
        return None
    return TileRef(
        tileset_url=f"/tiles/{snapshot.timestamp_s:.2f}/tileset.json",
        timestamp_s=snapshot.timestamp_s,
    )


@app.get("/timeline/latest")
def timeline_latest() -> TileRef | None:
    snapshot = timeline.latest()
    if snapshot is None:
        return None
    return TileRef(
        tileset_url=f"/tiles/{snapshot.timestamp_s:.2f}/tileset.json",
        timestamp_s=snapshot.timestamp_s,
    )


# NiceGUI mounts a catch-all route at "/" for its own pages/assets -- it must
# be wired up last, after every plain FastAPI route above, or it shadows them.
register_viewer(timeline)  # defines the /viewer page itself
ui.run_with(app, title="disaster-map")
