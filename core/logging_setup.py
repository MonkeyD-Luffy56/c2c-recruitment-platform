"""Central logging configuration: console + rotating file."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
_CONFIGURED = False


def setup_logging(log_dir: Path, level: str = "INFO", console: bool = True) -> logging.Logger:
    """Configure the root 'c2c' logger once. Safe to call repeatedly."""
    global _CONFIGURED
    logger = logging.getLogger("c2c")
    logger.setLevel(level)
    if _CONFIGURED:
        return logger

    log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        log_dir / "app.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(logging.Formatter(_FORMAT))
    logger.addHandler(file_handler)

    if console:
        stream = logging.StreamHandler()
        stream.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        stream.setLevel(logging.WARNING)  # keep CLI output clean; details go to the file
        # Records logged with extra={"file_only": True} are already shown to the user another way.
        stream.addFilter(lambda record: not getattr(record, "file_only", False))
        logger.addHandler(stream)

    logger.propagate = False
    _CONFIGURED = True
    return logger


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"c2c.{name}")
