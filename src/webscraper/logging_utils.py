"""Logging setup for the CLI and library use."""

from __future__ import annotations

import logging
import sys

LOGGER_NAME = "webscraper"
_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
_DATE_FORMAT = "%H:%M:%S"


def setup_logging(*, verbose: bool = False, quiet: bool = False) -> logging.Logger:
    """Configure the package logger. Verbose and quiet are mutually exclusive."""
    logger = logging.getLogger(LOGGER_NAME)
    logger.propagate = False
    logger.handlers.clear()

    if quiet:
        level = logging.ERROR
    elif verbose:
        level = logging.DEBUG
    else:
        level = logging.INFO
    logger.setLevel(level)

    handler = logging.StreamHandler(stream=sys.stderr)
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(_FORMAT, datefmt=_DATE_FORMAT))
    logger.addHandler(handler)
    return logger
