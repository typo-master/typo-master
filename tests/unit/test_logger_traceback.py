"""Regression: `logger.exception(...)` must keep the traceback.

Production showed `[ERROR] app.backend.workspaces: workspace reconciliation
could not read rows` with no stack at all (2026-12-29 05:18 / 06:53 in
/var/log/typomaster.out), which made a recurring failure impossible to diagnose.
Cause: ColoredFormatter.format() built its line from record.getMessage() only,
so record.exc_info was dropped on the floor.

These tests pin both behaviours the backend relies on: the message line keeps
its shape, and a traceback attached to the record reaches the output.
"""

import io
import logging
import sys

from src.agent_framework.logger import ColoredFormatter, get_logger


def _render(record: logging.LogRecord) -> str:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(ColoredFormatter())
    handler.emit(record)
    return stream.getvalue()


def test_plain_message_keeps_the_established_line_shape():
    record = logging.LogRecord(
        "typomaster.backend", logging.INFO, __file__, 1, "hello %s", ("world",), None
    )
    line = _render(record)
    assert "] [INFO    ] typomaster.backend: hello world" in line


def test_exception_info_is_kept_in_the_output():
    try:
        raise RuntimeError("mysql went away")
    except RuntimeError:
        record = logging.LogRecord(
            "app.backend.workspaces",
            logging.ERROR,
            __file__,
            1,
            "workspace reconciliation could not read rows",
            (),
            sys.exc_info(),
        )
    line = _render(record)
    assert "workspace reconciliation could not read rows" in line
    assert "Traceback (most recent call last)" in line
    assert "RuntimeError: mysql went away" in line


def test_logger_exception_helper_propagates_traceback():
    """The exact call the backend makes: get_logger(...).exception(...)."""
    stream = io.StringIO()
    logger = get_logger("test.traceback.propagation")
    logger.handlers.clear()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(ColoredFormatter())
    logger.addHandler(handler)
    logger.propagate = False

    try:
        raise ValueError("boom")
    except ValueError:
        logger.exception("something broke")

    out = stream.getvalue()
    assert "something broke" in out
    assert "Traceback (most recent call last)" in out
    assert "ValueError: boom" in out
