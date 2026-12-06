from __future__ import annotations

from fastapi.testclient import TestClient

from src.core.fusion import KEYFRAMES_FUSED_TOTAL
from src.data_pipeline.ingest import FRAMES_INGESTED_TOTAL
from src.data_pipeline.reconstruct import DENSIFY_OUTCOME_TOTAL, SNAPSHOT_BUILD_SECONDS
from src.streaming.api import app

client = TestClient(app)


def test_metrics_endpoint_exposes_prometheus_text_format() -> None:
    # Drive each metric at least once so its exposition includes a concrete
    # sample line, not just the HELP/TYPE comments a never-touched labeled
    # metric would still emit.
    FRAMES_INGESTED_TOTAL.labels(stream_id="metrics-test-stream").inc()
    KEYFRAMES_FUSED_TOTAL.labels(stream_id="metrics-test-stream").inc()
    DENSIFY_OUTCOME_TOTAL.labels(outcome="success").inc()
    with SNAPSHOT_BUILD_SECONDS.time():
        pass

    response = client.get("/metrics")

    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]

    body = response.text
    assert 'disaster_map_frames_ingested_total{stream_id="metrics-test-stream"}' in body
    assert 'disaster_map_keyframes_fused_total{stream_id="metrics-test-stream"}' in body
    assert "disaster_map_densify_outcome_total" in body
    assert 'outcome="success"' in body
    assert "disaster_map_snapshot_build_seconds" in body
