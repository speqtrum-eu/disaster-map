"""Proves src/utils/logging.py's `bind_stream_id` actually works across a
real `threading.Thread` boundary -- the gap `contextvars` docs don't spell
out (see that module's docstring).
"""

from __future__ import annotations

import logging
import threading

from src.utils.logging import _stream_id_var, bind_stream_id, get_logger


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def test_contextvar_set_before_thread_start_does_not_cross_into_it() -> None:
    """The gap this whole module exists to work around: a plain
    `threading.Thread` does *not* inherit the context of whichever thread
    called `.start()` the way an `asyncio` task spawned from that context
    would. If this ever started passing with `None` replaced by the parent's
    value, `bind_stream_id` could move to the caller side and this test
    would need updating along with it.
    """
    token = _stream_id_var.set("set-in-main-thread")
    try:
        seen: list[str | None] = []

        def target() -> None:
            seen.append(_stream_id_var.get())

        thread = threading.Thread(target=target)
        thread.start()
        thread.join()

        assert seen == [None]
    finally:
        _stream_id_var.reset(token)


def test_bind_stream_id_tags_records_when_entered_inside_the_background_thread() -> None:
    """Mirrors how orchestrator.run_stream_pipeline actually uses this: the
    background thread's own target function enters `bind_stream_id` itself,
    right after it starts running -- not the caller that constructs and
    starts the Thread.
    """
    logger = get_logger("tests.logging.thread_boundary")
    list_handler = _ListHandler()
    logger.addHandler(list_handler)
    try:

        def run_stream(stream_id: str) -> None:
            with bind_stream_id(stream_id):
                logger.info("frame ingested")

        threads = [
            threading.Thread(target=run_stream, args=(stream_id,))
            for stream_id in ("drone-1", "drone-2", "bodycam-1")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        tagged_stream_ids = {
            record.stream_id for record in list_handler.records  # type: ignore[attr-defined]
        }
        assert tagged_stream_ids == {"drone-1", "drone-2", "bodycam-1"}
    finally:
        logger.removeHandler(list_handler)


def test_bind_stream_id_does_not_leak_to_unrelated_logging_on_the_same_thread() -> None:
    logger = get_logger("tests.logging.no_leak")
    list_handler = _ListHandler()
    logger.addHandler(list_handler)
    try:
        with bind_stream_id("drone-1"):
            logger.info("inside")
        logger.info("outside")

        inside, outside = list_handler.records
        assert inside.stream_id == "drone-1"  # type: ignore[attr-defined]
        assert outside.stream_id == "-"  # type: ignore[attr-defined]
    finally:
        logger.removeHandler(list_handler)
