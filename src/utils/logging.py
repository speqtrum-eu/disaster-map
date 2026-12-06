"""Shared logging setup so every module logs consistently.

Also provides `bind_stream_id`, which tags every log record emitted while
it's active with the stream_id currently being processed. This exists
because `run_stream_pipeline` (src/data_pipeline/orchestrator.py) runs one
stream's whole ingest -> SLAM -> fusion -> timeline loop inside its own
background `threading.Thread`, and every module it calls into just does
`get_logger(__name__).info(...)` with no stream_id in sight -- with several
streams running concurrently there'd be no way to tell their log lines
apart.

`contextvars.ContextVar` is the right primitive for "ambient" request/task-
scoped state like this: it's automatically inherited by `asyncio` tasks
spawned from the same context, and exactly scoped to the call stack inside
the active `with` block, with no need to thread stream_id through every
function signature. But it is **not** inherited across a plain
`threading.Thread` boundary -- a new thread starts with its own fresh
context, not a copy of whatever context was active in the thread that
called `.start()` (`asyncio` tasks get copy-on-spawn via
`contextvars.copy_context()`; `threading.Thread` does not do this).
`tests/unit/test_logging.py` proves this with a real thread rather than
trusting that description. The practical consequence: `bind_stream_id` must
be entered *from inside* the background thread that does the logging (as
`run_stream_pipeline` does, right after it starts), not from the thread
that constructs and starts it (src/streaming/api.py) -- entering it there
would silently do nothing once the target function starts running on its
own thread.
"""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Iterator
from contextlib import contextmanager

from src.utils.config import settings

_stream_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "stream_id", default=None
)


class _StreamIdFilter(logging.Filter):
    """Stamps every record with the ambient stream_id, "-" when there isn't one.

    Reads `_stream_id_var` fresh on every call rather than capturing a value
    at construction time, so one filter instance (attached once per logger
    in `get_logger`) stays correct across however many streams' threads log
    through that same named logger over the process's lifetime.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.stream_id = _stream_id_var.get() or "-"
        return True


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s %(name)s [stream=%(stream_id)s]: %(message)s"
            )
        )
        handler.addFilter(_StreamIdFilter())
        logger.addHandler(handler)
        logger.setLevel(settings.log_level)
    return logger


@contextmanager
def bind_stream_id(stream_id: str) -> Iterator[None]:
    """Tag every log record emitted in this context with `stream_id`.

    Must be entered from inside the thread/task that will actually do the
    logging -- see the module docstring for why a plain `threading.Thread`
    boundary breaks the usual "set it once in the caller" pattern.
    """
    token = _stream_id_var.set(stream_id)
    try:
        yield
    finally:
        _stream_id_var.reset(token)
