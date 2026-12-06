# disaster-map

Live 3D mapping from drone and body-cam RTSP/RTMP streams. Multiple
simultaneous streams fuse into one shared, continuously-updated point
cloud/mesh map, viewable and scrubbable in time in a browser.

See [`docs/architecture.md`](docs/architecture.md) for the full design —
pipeline, the vendor-agnostic (AMD/Intel/NVIDIA) compute strategy, and the
explicit decisions this is built on. Short version:

- **Ingest** (`src/data_pipeline/ingest.py`): ffmpeg, VA-API hardware decode
  where available (Intel/AMD, or software fallback), RTSP/RTMP.
- **SLAM** (`src/core/slam_agent.py`): one ORB-SLAM3-style agent per stream,
  CPU-bound. The native binary isn't vendored here (see the module
  docstring) — `MockSLAMAgent` lets everything downstream be developed and
  tested without it.
- **Fusion** (`src/core/fusion.py`): DVM-SLAM-style collaborative pose-graph
  fusion, merging all active streams into one shared, GPS/IMU-anchored map.
- **Reconstruction** (`src/data_pipeline/reconstruct.py`): dense point cloud
  + mesh via Open3D (TSDF/Poisson), CPU-first.
- **Timeline** (`src/data_pipeline/timeline_store.py`): snapshot+delta log
  so "map state at time T" can be replayed without rederiving history.
- **Viewer** (`src/streaming/api.py`, `src/streaming/viewer.py`): FastAPI +
  NiceGUI in one process, no Node/npm — browse to `/viewer` for the live,
  time-scrubbable 3D scene.

## Running it

```bash
pip install -r requirements.txt
cp config/.env.example .env   # then edit as needed
uvicorn src.streaming.api:app --reload
```

Open `http://localhost:8000/viewer` for the 3D viewer. REST endpoints
(`POST /streams`, `GET /timeline/at/{t}`, `GET /timeline/latest`) are at the
same root.

Or with Docker (default profile targets vendor-agnostic `/dev/dri` GPU
passthrough — no NVIDIA/nvidia-container-toolkit dependency):

```bash
docker compose -f docker/docker-compose.yml up --build
```

## Testing

```bash
pytest tests/unit tests/integration
```

(`tests/e2e` needs a running deployment — see the test file for how it's
gated.) Linting matches CI: `black`, `isort`, `flake8`, `mypy`, `ruff`,
`bandit` — all configured in `pyproject.toml`/`.flake8`.

## Status

This is initial project scaffolding, not a working SLAM pipeline yet. The
native SLAM binary, the collaborative pose-graph solve, and GPS/IMU scale
resolution are all explicit TODOs in the relevant modules — see
`docs/architecture.md`'s "Open items" section for what's deliberately
deferred and why.
