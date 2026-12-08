"""Sanitized performance timing helpers (no PHI / secrets in logs)."""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from typing import Iterator

logger = logging.getLogger(__name__)


@contextmanager
def timed(stage: str, **meta: object) -> Iterator[dict[str, float]]:
    """Log elapsed ms for a stage. Meta values must be non-PHI (ids truncated by caller)."""
    bucket: dict[str, float] = {"ms": 0.0}
    start = time.perf_counter()
    try:
        yield bucket
    finally:
        bucket["ms"] = (time.perf_counter() - start) * 1000.0
        extra = " ".join(f"{k}={v}" for k, v in meta.items() if v is not None)
        logger.info(
            "perf stage=%s ms=%.1f%s",
            stage,
            bucket["ms"],
            f" {extra}" if extra else "",
        )


def now() -> float:
    return time.perf_counter()


def elapsed_ms(start: float) -> float:
    return (time.perf_counter() - start) * 1000.0
