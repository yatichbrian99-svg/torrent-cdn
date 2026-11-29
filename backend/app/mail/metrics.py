"""Process-local mail counters.

Why not Prometheus: this backend has no metrics stack, and pulling in a client
library plus an exposition endpoint is a larger change than the feature being
measured. These counters are cheap, monotonic, and read by the operator through
the admin-only mail status endpoint — enough to answer "is mail flowing, and
where is it failing?" without adding a dependency or a new public surface.

Counters are per process. With several workers each keeps its own totals; that is
acceptable for an operator dashboard, and it is stated here so nobody later
mistakes them for cluster-wide truth.
"""

from __future__ import annotations

import threading
from collections import Counter

# Every counter the code may emit. Keeping the list closed means a typo shows up
# as a zero instead of inventing a new series at runtime.
COUNTERS: tuple[str, ...] = (
    # outbound
    "send_attempted",
    "send_accepted",
    "send_failed",
    "send_skipped",
    "send_retried",
    "posta_unavailable",
    # inbound webhook
    "webhook_received",
    "webhook_rejected",
    "webhook_duplicate",
    "webhook_rate_limited",
    "inbound_processed",
    "inbound_rejected",
)


class MailMetrics:
    """Thread-safe counters. Deliberately tiny: no labels, no histograms."""

    def __init__(self) -> None:
        self._counts: Counter[str] = Counter()
        self._lock = threading.Lock()

    def incr(self, name: str, amount: int = 1) -> None:
        if name not in COUNTERS:  # pragma: no cover - programming error
            raise KeyError(f"unknown mail counter {name!r}")
        with self._lock:
            self._counts[name] += amount

    def snapshot(self) -> dict[str, int]:
        """Every counter, including the ones still at zero."""
        with self._lock:
            return {name: self._counts.get(name, 0) for name in COUNTERS}

    def reset(self) -> None:
        """Testing hook."""
        with self._lock:
            self._counts.clear()


METRICS = MailMetrics()
