"""Per-run file logging.

The console stays operator-facing; the run log keeps the full stream for later
diagnosis. One handler per run, removed on shutdown.
"""

from __future__ import annotations

import logging
from pathlib import Path


def attach_run_log(
    run_dir: Path | str,
    *,
    logger_name: str = "",
    level: int = logging.INFO,
    filename: str = "run.log",
) -> logging.Handler:
    path = Path(run_dir) / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(path, encoding="utf-8", delay=True)
    handler.setLevel(level)
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )
    logger = logging.getLogger(logger_name)
    logger.addHandler(handler)
    return handler


def detach_run_log(
    handler: logging.Handler | None,
    *,
    logger_name: str = "",
) -> None:
    if handler is None:
        return
    logger = logging.getLogger(logger_name)
    logger.removeHandler(handler)
    handler.close()


__all__ = ["attach_run_log", "detach_run_log"]
