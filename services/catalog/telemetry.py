"""
Telemetry primitives for the Catalog service.

Extracted from the HTTP layer so that instrumentation logic can be tested
independently of the HTTP server. This is the first lesson in testability:
pure functions and data structures are easy to test; HTTP handlers are not.
"""

import time
import json
import threading
import math


class Counter:
    """
    A monotonically increasing integer counter.

    Counters only ever go up (within a process lifetime). The metrics
    collection system (Prometheus, later) computes the rate of change
    between scrapes rather than using the raw value. This is why you
    can meaningfully ask "requests per second" from a counter that only
    ever increases.
    """

    def __init__(self, name, help_text):
        self.name = name
        self.help_text = help_text
        self._value = 0
        self._lock = threading.Lock()

    def inc(self, amount=1):
        with self._lock:
            self._value += amount

    def get(self):
        with self._lock:
            return self._value

    def reset(self):
        """
        Reset to zero. Only used in tests — never call this in production code.
        A reset counter violates the monotonic contract and will confuse any
        scraper computing rates from delta values.
        """
        with self._lock:
            self._value = 0


class Summary:
    """
    Records individual observations and computes quantiles on demand.

    This is intentionally simplified. A production Prometheus summary has
    known limitations we'll address in Lesson 2 when we switch to a
    Histogram with fixed buckets. For now, computing quantiles from raw
    observations lets you see exactly what a quantile is.
    """

    def __init__(self, name, help_text):
        self.name = name
        self.help_text = help_text
        self._observations = []
        self._lock = threading.Lock()

    def observe(self, value):
        with self._lock:
            self._observations.append(value)

    def quantile(self, q):
        with self._lock:
            data = sorted(self._observations)

        if not data:
            return 0.0

        idx = min(int(math.ceil(q * len(data))) - 1, len(data) - 1)
        return data[idx]

    def count(self):
        with self._lock:
            return len(self._observations)

    def reset(self):
        """Test-only. See Counter.reset() for why this must not be called in production."""
        with self._lock:
            self._observations = []


class Registry:
    """
    Holds all metrics for a process and renders them in Prometheus text format.

    In production you would use prometheus_client's CollectorRegistry.
    We're writing this ourselves so the exposition format is not magic.
    """

    def __init__(self):
        self._metrics = []

    def register(self, metric):
        self._metrics.append(metric)
        return metric

    def render(self):
        """
        Produce Prometheus text format (version 0.0.4).

        Every metric block has:
          # HELP <name> <description>
          # TYPE <name> <type>
          <name>{<labels>} <value>
        """
        lines = []

        for metric in self._metrics:
            if isinstance(metric, Counter):
                lines.append(f"# HELP {metric.name} {metric.help_text}")
                lines.append(f"# TYPE {metric.name} counter")
                lines.append(f'{metric.name}{{service="catalog"}} {metric.get()}')
                lines.append("")

            elif isinstance(metric, Summary):
                lines.append(f"# HELP {metric.name} {metric.help_text}")
                lines.append(f"# TYPE {metric.name} summary")
                for q in [0.5, 0.95, 0.99]:
                    v = metric.quantile(q)
                    lines.append(
                        f'{metric.name}{{service="catalog",quantile="{q}"}} {v:.6f}'
                    )
                lines.append(
                    f'{metric.name}_count{{service="catalog"}} {metric.count()}'
                )
                lines.append("")

        return "\n".join(lines)


def make_logger(service_name):
    """
    Returns a structured logging function bound to a service name.

    Returns a callable: log(level, message, **kwargs)
    Every call emits one JSON line to stdout.

    Returning a function (rather than a class) keeps callers simple.
    The service name is captured in the closure.
    """

    def log(level, message, **kwargs):
        entry = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "level": level,
            "service": service_name,
            "message": message,
        }
        entry.update(kwargs)
        print(json.dumps(entry), flush=True)

    return log


# ── Module-level registry and metrics for the catalog service ────────────────
# These are the actual instances used by app.py.
# Tests use their own isolated instances — never these globals.

registry = Registry()

requests_total = registry.register(Counter(
    "http_requests_total",
    "Total HTTP requests received",
))

errors_total = registry.register(Counter(
    "http_errors_total",
    "Total HTTP requests that resulted in an error",
))

request_duration = registry.register(Summary(
    "http_request_duration_seconds",
    "Request duration in seconds",
))

log = make_logger("catalog")