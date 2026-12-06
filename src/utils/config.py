"""Centralized, environment-backed settings. See config/.env.example."""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="DISASTER_MAP_")

    database_url: str = "postgresql+asyncpg://disaster_map:disaster_map@localhost:5432/disaster_map"
    object_storage_endpoint: str = "localhost:9000"
    object_storage_bucket: str = "disaster-map-frames"
    object_storage_access_key: str = "minioadmin"
    object_storage_secret_key: str = "minioadmin"

    # Must bind all interfaces to be reachable from other containers.
    api_host: str = "0.0.0.0"  # nosec B104
    api_port: int = 8000

    # Seconds between full map snapshots in timeline_store; deltas fill the gaps.
    timeline_snapshot_interval_s: float = 10.0

    # --- Depth densification placeholders (src/data_pipeline/reconstruct.py) ---
    # No real per-camera calibration exists anywhere in this codebase yet
    # (neither ingest.Frame nor the SLAM agent protocol carries intrinsics),
    # so back-projection assumes one shared horizontal FOV, square pixels,
    # and a centered principal point for every stream. A typical
    # drone/action-cam horizontal FOV (~70deg) is used as a placeholder.
    # Replace with real per-stream calibration once available.
    depth_camera_horizontal_fov_deg: float = 70.0

    # Depth-Anything-V2 (the model densify() loads) predicts *relative*,
    # affine-invariant disparity, not metric depth -- same scale ambiguity
    # monocular SLAM already has (see src/core/fusion.py). These bounds are
    # a placeholder linear remap of each frame's min/max disparity into a
    # plausible metric range for drone/bodycam footage, not a measurement.
    # Replace once real scale recovery (e.g. fusion.py's GPS/IMU anchoring)
    # reaches reconstruct.py.
    depth_assumed_near_m: float = 0.5
    depth_assumed_far_m: float = 50.0

    log_level: str = "INFO"

    # --- REST API hardening (src/streaming/api.py, auth.py, schemas.py) ---

    # Shared secret required via the X-API-Key header for POST /streams
    # (src/streaming/auth.py). There's no safe default for a real secret, so
    # this one is deliberately obvious and insecure -- it exists only so the
    # app doesn't refuse to start in dev/test without a .env file. Always
    # set DISASTER_MAP_API_KEY to a real value outside local dev.
    api_key: str = "dev-only-insecure-change-me"

    # Hosts that StreamRegistration.url's SSRF check (src/streaming/schemas.py)
    # may resolve to a loopback/link-local/private address anyway, e.g. a
    # bodycam docking station on the same LAN as this service. Empty by
    # default -- opt in per-deployment, not a blanket allowance.
    stream_url_host_allowlist: list[str] = []

    # POST /streams rate limit, slowapi "<count>/<period>" syntax.
    stream_registration_rate_limit: str = "10/minute"


settings = Settings()
