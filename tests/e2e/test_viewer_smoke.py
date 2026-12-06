"""End-to-end viewer smoke test, via Playwright, against the NiceGUI /viewer
page served by src/streaming/api.py (single backend process, no separate
frontend service).

Skipped unless PLAYWRIGHT_BASE_URL points at a running backend -- CI's
test job starts `uvicorn src.streaming.api:app` in the background and sets
it to http://localhost:8000 (the in-memory TimelineStore the page reads by
default needs no Postgres/MinIO, so no docker-compose stack is required
just to load the page).
"""

from __future__ import annotations

import os

import pytest
from playwright.sync_api import sync_playwright

PLAYWRIGHT_BASE_URL = os.environ.get("PLAYWRIGHT_BASE_URL")

pytestmark = pytest.mark.skipif(
    not PLAYWRIGHT_BASE_URL,
    reason="no running backend to test against (set PLAYWRIGHT_BASE_URL)",
)


def test_viewer_loads() -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        try:
            page.goto(f"{PLAYWRIGHT_BASE_URL}/viewer")
            page.wait_for_load_state("networkidle")

            # ui.run_with(app, title="disaster-map") in src/streaming/api.py --
            # confirms NiceGUI actually mounted and served this page, not some
            # fallback/error document that happens to return 200.
            assert page.title() == "disaster-map"

            # ui.scene() (src/streaming/viewer.py) renders via three.js, which
            # stamps a data-engine attribute onto the canvas it creates -- this
            # is the one DOM artifact that proves the 3D scene itself mounted
            # client-side, not just that the surrounding NiceGUI chrome loaded.
            canvas = page.locator("canvas[data-engine*='three.js']")
            canvas.wait_for(state="attached", timeout=10_000)
            assert canvas.count() == 1

            box = canvas.bounding_box()
            assert box is not None
            assert box["width"] > 0
            assert box["height"] > 0
        finally:
            browser.close()
