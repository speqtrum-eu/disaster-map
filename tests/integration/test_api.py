import shutil
import subprocess  # nosec B404 -- fixed argv, no shell, test-only
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.streaming.api import app, timeline
from src.utils.config import settings

client = TestClient(app)
AUTH_HEADERS = {"X-API-Key": settings.api_key}


def test_register_stream() -> None:
    response = client.post(
        "/streams",
        json={"stream_id": "drone-1", "url": "rtsp://example.invalid/stream"},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200
    assert response.json() == {"status": "registered", "stream_id": "drone-1"}


def test_register_stream_rejects_missing_or_wrong_api_key() -> None:
    no_key_response = client.post(
        "/streams", json={"stream_id": "drone-no-key", "url": "rtsp://example.invalid/stream"}
    )
    assert no_key_response.status_code == 401

    wrong_key_response = client.post(
        "/streams",
        json={"stream_id": "drone-wrong-key", "url": "rtsp://example.invalid/stream"},
        headers={"X-API-Key": "definitely-not-the-real-key"},
    )
    assert wrong_key_response.status_code == 401


def test_register_stream_rejects_disallowed_url_scheme() -> None:
    response = client.post(
        "/streams",
        json={"stream_id": "drone-bad-scheme", "url": "http://example.invalid/stream"},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 422


def test_register_stream_rate_limit_triggers_on_repeated_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Use a limit string distinct from the default ("10/minute") so this
    # test's hits don't share a bucket with (and don't get polluted by)
    # whatever other tests in this module already posted to /streams.
    monkeypatch.setattr(settings, "stream_registration_rate_limit", "3/minute")

    statuses = [
        client.post(
            "/streams",
            json={"stream_id": f"rate-limit-{i}", "url": "rtsp://example.invalid/stream"},
            headers=AUTH_HEADERS,
        ).status_code
        for i in range(4)
    ]

    assert statuses[:3] == [200, 200, 200]
    assert statuses[3] == 429


def test_timeline_latest_empty_before_any_data() -> None:
    response = client.get("/timeline/latest")
    assert response.status_code == 200
    assert response.json() is None


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")
def test_registering_a_stream_feeds_the_timeline_over_time(tmp_path: Path) -> None:
    """Drives the real orchestrator wiring end to end: ingest -> SLAM -> fusion
    -> timeline -> API, against a synthetic clip generated here (not
    committed) so the test needs nothing beyond ffmpeg already being present.
    """
    video_path = tmp_path / "clip.mp4"
    subprocess.run(  # nosec B603 B607
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=2:size=64x64:rate=10",
            str(video_path),
        ],
        check=True,
        capture_output=True,
    )

    response = client.post(
        "/streams",
        json={"stream_id": "video-1", "url": str(video_path)},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200

    deadline = time.monotonic() + 15
    while timeline.latest() is None and time.monotonic() < deadline:
        time.sleep(0.1)
    assert timeline.latest() is not None

    # Give the background thread a moment to flush its final snapshot so
    # there's more than one timeline entry to compare against.
    deadline = time.monotonic() + 5
    while len(timeline._entries) < 2 and time.monotonic() < deadline:
        time.sleep(0.1)
    assert len(timeline._entries) >= 2

    early_t = timeline._entries[0].timestamp_s

    early_response = client.get(f"/timeline/at/{early_t}")
    latest_response = client.get("/timeline/latest")
    assert early_response.status_code == 200
    assert latest_response.status_code == 200

    early_ref = early_response.json()
    latest_ref = latest_response.json()
    assert early_ref is not None
    assert latest_ref is not None
    assert early_ref["timestamp_s"] != latest_ref["timestamp_s"]
