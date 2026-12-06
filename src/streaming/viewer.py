"""Browser viewer, in pure Python.

NiceGUI's `ui.scene()` renders point clouds/meshes via three.js under the
hood, but nothing here writes or ships custom JavaScript — the whole
viewer, including the time-domain scrubber, is plain Python callbacks
mutating server-side UI state. NiceGUI runs its own reactive websocket
layer, so there's no need for a hand-rolled live-update channel: a
`ui.timer` polling `TimelineStore.latest()` *is* the live-update mechanism.

Scope note: this renders the fused map as a local 3D scene (whatever
coordinate frame MapFusion produces), not a geo-referenced globe. GPS/IMU
anchoring (src/core/fusion.py) fixes scale/orientation, not a literal
map backdrop — true geo-overlay (satellite imagery under the point cloud)
is explicitly out of scope for v1, see docs/architecture.md.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from nicegui import ui

from src.data_pipeline.timeline_store import TimelineStore

POLL_INTERVAL_S = 1.0


def register_viewer(timeline: TimelineStore) -> None:
    """Call once at startup; mounts the viewer at /viewer."""

    @ui.page("/viewer")
    def viewer_page() -> None:
        _build_viewer_page(timeline)


def _build_viewer_page(timeline: TimelineStore) -> None:
    is_live = {"value": True}

    with ui.column().classes("w-full h-screen gap-0"):
        with ui.scene().classes("w-full h-5/6") as scene:
            cloud = scene.point_cloud(points=[[0.0, 0.0, 0.0]], point_size=0.05)

        with ui.row().classes("w-full items-center gap-4 p-2"):
            live_button = ui.button("● Live")
            slider = (
                ui.slider(min=0, max=0, step=0.1, value=0).props("disable").classes("flex-grow")
            )
            time_label = ui.label("0.0s")

    def apply_snapshot(timestamp_s: float | None) -> None:
        snapshot = timeline.latest() if timestamp_s is None else timeline.at(timestamp_s)
        if snapshot is None:
            return
        points = np.asarray(snapshot.point_cloud.points, dtype=np.float64)
        if points.size:
            cloud.set_points(points.tolist())
        time_label.text = f"{snapshot.timestamp_s:.1f}s"

        latest = timeline.latest()
        if latest is not None:
            slider.props(f"max={max(latest.timestamp_s, 0.1)}")

    def toggle_live() -> None:
        is_live["value"] = not is_live["value"]
        live_button.text = "● Live" if is_live["value"] else "○ Live"
        if is_live["value"]:
            slider.props("disable")
            apply_snapshot(None)
        else:
            slider.props(remove="disable")

    def on_slider_change(event: Any) -> None:
        if not is_live["value"]:
            apply_snapshot(float(event.value))

    live_button.on_click(toggle_live)
    slider.on_value_change(on_slider_change)
    ui.timer(POLL_INTERVAL_S, lambda: apply_snapshot(None) if is_live["value"] else None)
