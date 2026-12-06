"""RTSP/RTMP stream ingestion via ffmpeg, with vendor-agnostic hardware decode.

Decode backend is selected once via src.utils.compute.detect_capabilities():
VA-API (Intel/AMD, uniform codepath) preferred, NVDEC if only CUDA is
present, software decode as the universal fallback. Nothing here branches
on GPU vendor directly.
"""

from __future__ import annotations

import subprocess  # nosec B404 -- used only with fixed argv, never shell=True
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from prometheus_client import Counter

from src.utils.compute import ComputeCapabilities, detect_capabilities
from src.utils.logging import get_logger

logger = get_logger(__name__)

FRAMES_INGESTED_TOTAL = Counter(
    "disaster_map_frames_ingested_total",
    "Frames decoded from a stream's source and handed off to the SLAM agent.",
    ["stream_id"],
)


@dataclass(frozen=True)
class Frame:
    stream_id: str
    timestamp_s: float
    path: Path


def _ffmpeg_hwaccel_args(caps: ComputeCapabilities) -> list[str]:
    backend = caps.decode_backend
    if backend == "vaapi":
        render_node = caps.vaapi_render_nodes[0]
        return ["-hwaccel", "vaapi", "-hwaccel_device", render_node]
    if backend == "nvdec":
        return ["-hwaccel", "cuda"]
    return []


def stream_frames(
    stream_id: str,
    url: str,
    output_dir: Path,
    fps: float = 10.0,
    caps: ComputeCapabilities | None = None,
) -> Iterator[Frame]:
    """Pull decoded frames from an RTSP/RTMP URL as they arrive.

    `url` accepts both `rtsp://` and `rtmp://` — ffmpeg dispatches on the
    scheme itself, no branching needed here.
    """
    caps = caps or detect_capabilities()
    output_dir.mkdir(parents=True, exist_ok=True)
    logger.info("ingesting %s (%s) via %s decode", stream_id, url, caps.decode_backend)

    pattern = output_dir / f"{stream_id}_%08d.jpg"
    cmd = [
        "ffmpeg",
        *_ffmpeg_hwaccel_args(caps),
        "-i",
        url,
        "-vf",
        f"fps={fps}",
        "-f",
        "image2",
        str(pattern),
    ]

    # argv list, no shell, so no injection; `url` is API-supplied (SSRF-style
    # exposure if unrestricted is a product-level concern for the API layer
    # -- e.g. allowlisting source networks -- not a code-safety bug here).
    # Also accepts a local file path (ffmpeg dispatches on that the same way
    # it does rtsp://*/rtmp://*), which is how this is exercised in tests.
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)  # nosec B603
    seen: set[Path] = set()

    def _new_frames() -> Iterator[Frame]:
        for frame_path in sorted(output_dir.glob(f"{stream_id}_*.jpg")):
            if frame_path in seen:
                continue
            seen.add(frame_path)
            FRAMES_INGESTED_TOTAL.labels(stream_id=stream_id).inc()
            yield Frame(stream_id=stream_id, timestamp_s=time.time(), path=frame_path)

    try:
        while proc.poll() is None:
            yield from _new_frames()
            time.sleep(1.0 / fps)
        # A short local-file source can finish between two poll ticks (or
        # before the first one); one last catch-up pass after the loop
        # exits is what actually picks up its final frames.
        yield from _new_frames()
    finally:
        proc.terminate()


def temp_frame_dir(stream_id: str) -> Path:
    return Path(tempfile.gettempdir()) / "disaster-map" / stream_id
