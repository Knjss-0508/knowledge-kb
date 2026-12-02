"""Process-local, aggregate-only diagnostics for sampled scope capture attempts."""

import logging
from collections import Counter
from enum import Enum
from threading import Lock
from time import monotonic


class ReplayScopeOutcome(str, Enum):
    QUESTION_LENGTH = "question_length"
    NONFINITE_THRESHOLD = "nonfinite_threshold"
    KEY_LIMIT = "key_limit"
    UNTRUSTED_CATEGORY = "untrusted_category"
    UNTRUSTED_BRAND = "untrusted_brand"
    UNTRUSTED_MODEL = "untrusted_model"
    EMBEDDING_UNAVAILABLE = "embedding_unavailable"
    WINDOW_CLOSED = "window_closed"
    STORED = "stored"
    REUSED = "reused"
    PARTIALLY_REUSED = "partially_reused"
    TELEMETRY_FAILED = "telemetry_failed"


logger = logging.getLogger(__name__)
_lock = Lock()
_counts: Counter[ReplayScopeOutcome] = Counter()
_next_flush: float | None = None
_FLUSH_SECONDS = 60


def record_replay_scope_outcome(outcome: ReplayScopeOutcome) -> None:
    """Use only fixed outcomes; never accept a request, catalogue key or ID."""
    global _next_flush
    with _lock:
        now = monotonic()
        _counts[outcome] += 1
        if _next_flush is None:
            _next_flush = now + _FLUSH_SECONDS
        elif now >= _next_flush:
            summary = " ".join(f"{item.value}={_counts[item]}" for item in ReplayScopeOutcome)
            _counts.clear()
            _next_flush = now + _FLUSH_SECONDS
            # The default server logging configuration emits warnings, not app INFO.
            logger.warning("blind_replay_pilot_outcomes %s", summary)
