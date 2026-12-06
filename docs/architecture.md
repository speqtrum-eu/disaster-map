# Architecture

## Problem

Ingest live RTSP/RTMP video from drones and body-cams, reconstruct a 3D map of
the scene (point cloud / mesh now, Gaussian splats later), fuse multiple
simultaneous streams into one shared coherent map, and let a browser client
scrub that map back and forth in time as it evolves.

## Decisions on record

These were chosen explicitly (2026-11-20) and drive everything below:

| Question | Decision |
|---|---|
| 3D representation for v1 | Point cloud + mesh. Gaussian splats are a v2 visual layer on top, not a blocker. |
| Compute target | Server/cloud GPU, one reconstruction worker per active stream. |
| Multi-stream handling | Fuse into one shared, continuously-updated map (collaborative SLAM), not independent per-stream maps. |
| Licensing posture | Copyleft / non-commercial-research licenses acceptable (internal, public-safety use). |
| GPU vendor | **Vendor-agnostic.** No hard dependency on NVIDIA/CUDA anywhere in the critical path. Must run on AMD and Intel GPUs (confirmed dev hardware: AMD RX 9070 XT). |
| Viewer stack | **Pure Python.** No Node/npm/React/Vite toolchain anywhere in the repo. NiceGUI (`ui.scene()`) running in-process with FastAPI, not a separate frontend service. |

The vendor-agnostic requirement is the one with the most architectural
teeth, so it's addressed first.

## Vendor-agnostic compute strategy

The naive version of this stack (ORB-SLAM3 + CUDA NVDEC + gsplat) is
NVIDIA-locked in two places: hardware video decode and the Gaussian-splat
rasterizer. Everything else in the pipeline is either already CPU-bound or
has a real cross-vendor path as of late 2026:

- **Sparse SLAM tracking (ORB-SLAM3 / DVM-SLAM).** CPU-only by construction
  — OpenCV, Eigen, g2o, DBoW2. No GPU involved at all. This is the core
  pose-estimation path and it's vendor-neutral for free.
- **Video decode.** Use VA-API, not vendor SDKs (NVDEC/QuickSync as separate
  codepaths). VA-API is implemented by Intel's `iHD`/`i965` drivers and by
  Mesa's `radeonsi`/`RADV` for AMD, and ffmpeg/gstreamer both support it
  uniformly (`-hwaccel vaapi -hwaccel_device /dev/dri/renderD128`). Software
  decode via libav is the universal fallback when no `/dev/dri` render node
  is present (e.g. in a CI container).
- **Depth-densification inference** (optional neural monocular depth to
  speed up point-cloud densification beyond pure multi-view triangulation).
  Export models once to ONNX, run via **ONNX Runtime** with the execution
  provider chosen at startup based on detected hardware: OpenVINO EP (Intel
  CPU/iGPU/NPU), ROCm/MIGraphX EP (AMD), CPU EP as universal fallback. CUDA
  EP is supported by the same code path but never required.

  Implemented in `src/data_pipeline/reconstruct.py::densify()`. Model:
  **Depth-Anything-V2-Small** (`depth-anything/Depth-Anything-V2-Small-hf`,
  DINOv2-small backbone, 24.8M params), **Apache-2.0** licensed — chosen
  over MiDaS-small specifically for license clarity (MiDaS mixes MIT-
  licensed small checkpoints with non-commercial-licensed large ones in the
  same upstream repo/release; DA-V2-Small's license is unambiguous) and a
  straightforward export via `transformers` + `torch.onnx.export` (no
  custom-op surgery). `scripts/fetch_depth_model.py` downloads and exports
  it to `data/models/depth_anything_v2_small.onnx` (gitignored — too large
  for git, regenerate locally). It predicts *relative*, affine-invariant
  disparity, not metric depth, so `densify()` remaps it into a placeholder
  metric range before back-projection — the same kind of scale ambiguity
  monocular SLAM already has (see `src/core/fusion.py`); see
  `src/utils/config.py`'s `depth_assumed_near_m`/`depth_assumed_far_m` and
  `depth_camera_horizontal_fov_deg` for the exact placeholder assumptions
  (no real per-camera calibration exists anywhere in this codebase yet).

  **Measured benchmarks** (2026-11-24, this repo's actual dev box: AMD
  Ryzen 7 5800X, 8c/16t, and the AMD RX 9070 XT named above; model input
  364x364, batch size 1, `onnxruntime` 1.22–1.32 depending on the EP
  package, 20 timed runs after 3 warmup runs):

  | Execution provider | Latency (avg) | Throughput |
  |---|---|---|
  | `CPUExecutionProvider` | 72.7 ms | 13.8 fps |
  | `OpenVINOExecutionProvider` (CPU device — no Intel hardware on this box) | 77.2 ms | 13.0 fps |
  | `ROCMExecutionProvider` | — | **not actually runnable here** |

  The `ROCMExecutionProvider` result needs an explicit caveat: the
  `onnxruntime-rocm` wheel **does install** from PyPI and does report
  `ROCMExecutionProvider` as compiled in
  (`onnxruntime.get_available_providers()`), but creating an
  `InferenceSession` with it on this box fails at load time —
  `libhipblas.so.3: cannot open shared object file: No such file or
  directory` — because this host has the kernel-level AMDGPU/KFD compute
  interface (`/dev/kfd`, `/dev/dri`) but **no ROCm userspace stack**
  installed (no `/opt/rocm`, no `rocm-smi`/`rocminfo`, no `libamdhip64`).
  `ort.InferenceSession(path, providers=[caps.inference_backend,
  "CPUExecutionProvider"])` handles this gracefully in practice — onnxruntime
  logs the load failure and **silently falls back** to the next provider in
  the list, so `densify()` still runs correctly on CPU rather than crashing;
  `session.get_providers()` is logged so this fallback is visible, not
  silent to an operator reading logs. A real ROCm/MIGraphX number needs a
  box with the ROCm userspace stack actually installed (`rocm-smi`,
  `libamdhip64`, etc., not just the kernel driver) — tracked as a follow-up,
  not fabricated here. The OpenVINO number above is a real measurement too,
  but on this box it's exercising OpenVINO's CPU plugin (no Intel iGPU/NPU
  present), so it isn't evidence of an OpenVINO *advantage* — only that the
  EP loads and runs correctly as a fallback path on non-Intel hardware.
- **Dense meshing** (TSDF fusion, Poisson surface reconstruction). Open3D's
  CPU path handles this; no GPU required. Open3D's CUDA-only GPU core is
  treated as an opportunistic speedup, never load-bearing.
- **Gaussian splats (v2).** The historically CUDA-only `diff-gaussian-
  rasterization` kernel is no longer the only option: `gsplat`
  (nerfstudio-project) now ships an official ROCm/HIP build for AMD Instinct
  and Radeon GPUs (hipify-translated at build time), alongside the CUDA
  build, behind the same PyTorch-based API. Intel GPU training support is
  the one still-soft spot in the ecosystem — tracked as an open item,
  revisit via Intel's IPEX/XPU PyTorch backend when v2 starts. Splat
  *rendering* in the browser (WebGL via NiceGUI's `ui.scene()`, itself
  three.js under the hood) is already 100% vendor-agnostic regardless of
  server-side training — it runs on whatever GPU backs the viewer's own
  browser.
- **Docker GPU passthrough.** Default compose config mounts `/dev/dri`
  (works for both Intel and AMD VA-API/compute), not `--gpus all` /
  nvidia-container-toolkit. `docker/docker-compose.rocm.yml` is an optional
  override for ROCm compute (`/dev/kfd` + `/dev/dri`) once splat training
  lands; `docker/docker-compose.cuda.yml` exists only for contributors who
  happen to run NVIDIA hardware — never the default path.

`src/utils/compute.py` centralizes all of this: one place that probes what's
actually on the box (`/dev/dri` render nodes, ROCm via `/dev/kfd` /
`rocm-smi`, CUDA via `nvidia-smi` if present) and returns a capability
descriptor the rest of the pipeline reads instead of hardcoding a vendor.

## Pipeline

```
RTSP/RTMP streams (N drones + bodycams)
        │
        ▼
┌─────────────────────┐
│ src/data_pipeline/   │  ffmpeg/gstreamer ingest per stream, VA-API decode
│   ingest.py          │  where available. Emits timestamped frames +
│                      │  muxed telemetry (GPS/IMU — MISB KLV for drones,
│                      │  sidecar metadata for bodycams).
└──────────┬───────────┘
           ▼
┌─────────────────────┐
│ src/core/            │  One SLAM agent per stream (ORB-SLAM3 frontend).
│   slam_agent.py      │  Produces keyframes, sparse map points, camera
│                      │  poses. CPU-bound, runs per-stream in parallel.
└──────────┬───────────┘
           ▼
┌─────────────────────┐
│ src/core/            │  DVM-SLAM-style decentralized keyframe sharing +
│   fusion.py          │  pose-graph optimization. Merges all agents into
│                      │  ONE shared coordinate frame, anchored/scaled by
│                      │  GPS+IMU (monocular SLAM has no absolute scale).
└──────────┬───────────┘
           ▼
┌─────────────────────┐
│ src/data_pipeline/   │  Multi-view triangulation + TSDF/Poisson →
│   reconstruct.py     │  dense point cloud + mesh. Optional ONNX depth
│                      │  model to densify faster than geometry alone.
└──────────┬───────────┘
           ▼
┌─────────────────────┐
│ src/data_pipeline/   │  Append-only (timestamp, delta) log of map
│   timeline_store.py  │  updates. Periodic full snapshots + deltas in
│                      │  between so "map state at time T" can be
│                      │  replayed without re-deriving history.
└──────────┬───────────┘
           ▼
┌─────────────────────┐
│ src/visualization/   │  Converts snapshots into streamable web formats
│   tiling.py          │  for external GIS tooling (QGIS, Cesium, Potree):
│                      │  OGC 3D Tiles / Potree octrees. Not on the
│                      │  in-process viewer's critical path (see below).
└──────────┬───────────┘
           │
           ▼ (direct, in-process — bypasses tiling.py)
┌─────────────────────┐
│ src/streaming/       │  FastAPI: REST for stream registration + historical
│   api.py, viewer.py  │  tile export queries. Same process also runs the
│                      │  NiceGUI viewer (/viewer) via ui.run_with(app) —
│                      │  no separate frontend service, no Node/npm.
└──────────┬───────────┘
           ▼
     browser (plain HTTP, renders ui.scene() — WebGL via three.js,
     vendor-agnostic on whatever GPU backs the viewer's browser)
```

## Why NiceGUI for the viewer

The "GPU vendor" and "viewer stack" decisions above compound: once nothing
server-side can assume CUDA, and the toolchain must stay pure Python,
hand-rolling a React/Vite/CesiumJS SPA stopped being the simplest option.
NiceGUI's `ui.scene()` (three.js under the hood) covers what's actually
needed without ever touching JavaScript:

- `scene.point_cloud(...)` / `.set_points(...)` renders and live-updates
  point clouds directly from a `DenseMapSnapshot`'s numpy array — no tiling,
  no separate static-asset build step.
- `scene.gltf(...)` covers mesh and, later, Gaussian-splat glTF assets with
  the same call, so the v2 splat layer is a data swap, not a viewer rewrite.
- NiceGUI already runs its own reactive websocket layer, so `ui.timer(...)`
  polling `TimelineStore.latest()` *is* the live-update mechanism — no
  hand-rolled `/ws/live` channel to build or maintain (an earlier design
  had one; it's gone, see git history if curious why).
- `ui.run_with(app)` mounts the whole viewer inside the existing FastAPI
  process. One Python service, one Docker image — not a separate `frontend`
  container with its own Dockerfile/nginx/build step.

Trade-off accepted: NiceGUI's scene is a local 3D view, not a geo-referenced
globe the way CesiumJS is. GPS/IMU anchoring (`src/core/fusion.py`) still
fixes scale/orientation of the fused map, but there's no satellite-imagery
backdrop under the point cloud in v1 — that would be a deliberate addition
later (e.g. projecting into a local ENU frame and rendering a basemap
texture under the scene), not something this stack gives you for free.

## Observability

Multiple streams run their whole ingest → SLAM → fusion → timeline loop
concurrently, each in its own background `threading.Thread`
(`src/data_pipeline/orchestrator.py::run_stream_pipeline`, started from
`POST /streams` in `src/streaming/api.py`), so two things matter once
there's more than one stream running: telling their log lines apart, and
seeing fleet-wide health without reading logs.

- **Log correlation.** `src/utils/logging.py::bind_stream_id` is a
  `contextvars.ContextVar`-backed context manager; every log record emitted
  while it's active is tagged with that stream_id via a `logging.Filter`,
  with no call site needing to pass it explicitly. The one gotcha: a plain
  `threading.Thread` does *not* inherit the context of whichever thread
  called `.start()` (unlike an `asyncio` task spawned from the same
  context), so `bind_stream_id` is entered from *inside*
  `run_stream_pipeline` itself, right after the background thread starts
  running — not by `api.py` before starting it. See that module's docstring
  and `tests/unit/test_logging.py` for a real-thread proof.
- **Metrics.** `prometheus_client.make_asgi_app()` is mounted at `/metrics`
  in `src/streaming/api.py`. Business metrics live at their natural call
  sites rather than behind a central module: frames ingested per stream
  (`ingest.py`'s `FRAMES_INGESTED_TOTAL`), keyframes fused per stream
  (`fusion.py`'s `KEYFRAMES_FUSED_TOTAL`), snapshot build latency
  (`reconstruct.py`'s `SNAPSHOT_BUILD_SECONDS`), and — because
  `reconstruct.py::densify()` already degrades gracefully to "return the
  sparse cloud unchanged" when the depth model file is missing, rather than
  crashing — a labeled `DENSIFY_OUTCOME_TOTAL{outcome="success"|"degraded"}`
  counter, so that silent fleet-wide degradation shows up on `/metrics`
  instead of only as a log line someone has to go looking for.

## Data formats

| Artifact | Format | Why |
|---|---|---|
| Raw frames / recordings | Stored in object storage, not reprocessed through the DB | Replay / offline reprocessing / debugging |
| Camera poses, keyframes, timeline index | PostgreSQL + PostGIS. Implemented: `src/data_pipeline/models.py` (SQLAlchemy + GeoAlchemy2, `map_points` as a `MULTIPOINTZ` geometry column), migrated via Alembic (`alembic/`), queried through `timeline_store.PostgresTimelineStore` behind the same interface as the in-memory `TimelineStore` | Geospatial queries, join against GPS/IMU telemetry |
| Dense snapshot blobs (point cloud / mesh) at rest | `.ply`, pushed to MinIO (S3-compatible) via `src/data_pipeline/blob_store.py` + boto3; only the object key lives in Postgres (`TimelineEntryRow.snapshot_blob_key`) | Open3D's own serializable format; keeps large blobs out of the DB row |
| Point cloud / mesh, in-process viewer | Plain numpy arrays via `DenseMapSnapshot` → `ui.scene().point_cloud()/.gltf()` | No intermediate format needed in-process |
| Point cloud / mesh, external GIS export | OGC 3D Tiles (primary), Potree octree / `.ply` (fallback) — `src/visualization/tiling.py` | Interop with QGIS/Cesium/Potree outside this app |
| Gaussian splats (v2) | glTF-embedded splat extension or `.ply`/`.spz`, fed to `scene.gltf()` | Matches the same NiceGUI/three.js renderer, no new viewer code |

## REST API hardening (POST /streams)

`POST /streams` (`src/streaming/api.py`) is the only state-changing REST
endpoint and the one that reaches `src/data_pipeline/ingest.py`'s
`subprocess.Popen(["ffmpeg", ..., url, ...])`, so it's the one hardened:

- **Auth.** A static shared secret checked via the `X-API-Key` header
  (`src/streaming/auth.py`'s `require_api_key` FastAPI dependency), compared
  with `hmac.compare_digest`. Configured via `settings.api_key`
  (`DISASTER_MAP_API_KEY`) -- its in-repo default is a deliberately obvious,
  insecure dev placeholder (`"dev-only-insecure-change-me"`), not a safe
  value; always override it outside local dev. This is a single shared key,
  not per-user auth -- fine for "keep this off the open internet", not a
  real identity/authz system.
  Applied **only** to `POST /streams` -- `GET /timeline/*` stays
  unauthenticated (read-only, low risk), and **`/viewer` (NiceGUI) is a
  known gap, deliberately left unauthenticated**: NiceGUI's own session
  model doesn't mesh trivially with a header-based key, and reworking that
  is out of scope for this pass.
- **URL validation (`src/streaming/schemas.py`'s `StreamRegistration.url`
  validator).** Only `rtsp://`/`rtmp://` schemes are accepted from real
  callers, plus a bare local file path (no scheme) so the ffmpeg-backed
  integration test can keep posting a `tmp_path` clip. As defense in depth
  beyond the scheme check, `rtsp://`/`rtmp://` hosts are resolved and
  rejected if they land in a loopback/link-local/private/reserved/multicast
  range, unless the hostname is listed in
  `settings.stream_url_host_allowlist`. **This is a reasonable v1
  mitigation for the obvious cases (pointing the server at itself or its
  internal network), not complete SSRF protection** -- the resolution
  happens once at registration time, so a TOCTOU window exists (DNS can
  answer differently moments later when ffmpeg actually connects), and a
  hostile DNS server can simply lie to this check too.
- **Rate limiting.** `POST /streams` is limited via `slowapi`
  (`settings.stream_registration_rate_limit`, default `10/minute`, keyed by
  client IP). No other route is rate-limited.

## Open items / explicitly deferred

- `/viewer` has no auth of any kind (see "REST API hardening" above) --
  accepted gap for this pass, not solved.


- Intel GPU path for Gaussian-splat *training* (v2) — rendering is already
  vendor-agnostic; only server-side splat optimization is unresolved for
  Intel. Revisit via IPEX/XPU when v2 starts.
- Collaborative-SLAM pose-graph fusion (`src/core/fusion.py`) is implemented
  with GTSAM: per-agent scale recovery against GPS/IMU anchors (least-squares
  over anchor-pair displacements) and a factor graph (odometry
  `BetweenFactorPose3` chains per agent, `GPSFactor` priors from anchors,
  solved with `LevenbergMarquardtOptimizer`). What's still open: real
  cross-agent loop-closure detection — recognizing that two different agents
  observed the same physical place from visual similarity — needs real
  multi-stream footage and native SLAM place-recognition that doesn't exist
  yet, so agents are currently only tied together via shared GPS anchoring,
  not via recognized shared geometry. Exact drift tuning across heterogeneous
  agents (drone vs. bodycam motion profiles differ a lot) also needs real
  footage and isn't something to guess at setup time.
- Scale/anchoring fallback when GPS is denied/jammed (a real disaster-
  response scenario) — v1 assumes GPS/IMU is available; a vision-only
  scale-recovery fallback is future work.
- Geo-referenced basemap under the point cloud (see "Why NiceGUI" trade-off
  above) — not built, not blocking v1.
- `PostgresTimelineStore` (`src/data_pipeline/timeline_store.py`) opens a
  fresh `AsyncEngine` per `.record()`/`.at()`/`.latest()` call rather than
  holding one open: asyncpg connections are bound to the event loop that
  created them, and each call runs its own `asyncio.run()`, so a pooled
  engine can't safely outlive one call. Fine at today's call volume
  (snapshot interval ~10s, viewer polling ~1s); revisit with a persistent
  event-loop thread if that stops being true. The initial Alembic
  migration (`alembic/versions/a1316de28997_initial_schema.py`) was
  hand-written against `models.py` rather than produced by `alembic
  revision --autogenerate`, since there was no live Postgres+PostGIS
  reachable in the sandbox this was built in (no Docker daemon) to diff
  against — re-run autogenerate once one is reachable to confirm nothing
  was missed by hand.
