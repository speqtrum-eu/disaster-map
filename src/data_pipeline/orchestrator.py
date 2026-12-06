"""Wires one stream's ingestion -> SLAM -> fusion -> timeline into a single
running pipeline.

`run_stream_pipeline` is blocking (it drains `ingest.stream_frames`, itself a
generator wrapped around a blocking ffmpeg subprocess), so callers must run
it off the event loop -- see `src/streaming/api.py`, which starts it on a
background thread per registered stream.
"""

from __future__ import annotations

from src.core.fusion import MapFusion
from src.core.slam_agent import MockSLAMAgent
from src.data_pipeline import ingest
from src.data_pipeline.timeline_store import TimelineStore
from src.utils.logging import bind_stream_id, get_logger

logger = get_logger(__name__)

# Frame-count based rather than wall-clock based: deterministic regardless
# of source fps, and keeps a live RTSP stream's TimelineStore from being
# hammered on every decoded frame (see TimelineStore's own docstring).
SNAPSHOT_EVERY_N_FRAMES = 10


def run_stream_pipeline(
    stream_id: str,
    url: str,
    fusion: MapFusion,
    timeline: TimelineStore,
    snapshot_every_n_frames: int = SNAPSHOT_EVERY_N_FRAMES,
) -> None:
    """Feed one stream's frames through SLAM, fusion, and the timeline.

    Runs until `url`'s source ends (a finite local file) or is cut off (a
    live rtsp://*/rtmp://* source runs indefinitely).
    """
    # Entered here, inside the background thread itself, not by the caller
    # before Thread(...).start() -- see src/utils/logging.py's module
    # docstring for why that distinction matters.
    with bind_stream_id(stream_id):
        agent = MockSLAMAgent(stream_id)
        output_dir = ingest.temp_frame_dir(stream_id)
        frame_count = 0
        last_timestamp_s = 0.0

        try:
            for frame in ingest.stream_frames(stream_id, url, output_dir=output_dir):
                agent.feed_frame(frame.timestamp_s, frame.path)
                for keyframe in agent.poll_keyframes():
                    fusion.ingest_keyframe(stream_id, keyframe)

                frame_count += 1
                last_timestamp_s = frame.timestamp_s
                if frame_count % snapshot_every_n_frames == 0:
                    timeline.record(frame.timestamp_s, fusion.fused_keyframes())
        finally:
            agent.close()
            # Flush a final snapshot for whatever's left since the last
            # periodic one, so a source that ends mid-interval isn't lost.
            if frame_count % snapshot_every_n_frames != 0:
                timeline.record(last_timestamp_s, fusion.fused_keyframes())
            logger.info("pipeline for %s stopped after %d frames", stream_id, frame_count)
