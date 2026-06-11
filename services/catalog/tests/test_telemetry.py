"""
Tests for telemetry.py

Testing philosophy for Beacon:
  - Test the logic that could silently break and mislead you in production.
  - Don't test the obvious (that Python addition works).
  - Don't test implementation details — test behaviour and contracts.
  - Keep tests fast. These run in milliseconds; they should run on every save.

We are testing telemetry primitives because:
  1. Incorrect counters produce incorrect dashboards and incorrect alerts.
     A counter that double-counts requests makes your error rate look half
     of what it is. That's a silent, dangerous failure.
  2. Incorrect quantile computation misleads on-call engineers.
     A p99 latency that's actually the p50 means your SLO is a fiction.
  3. Incorrect Prometheus text format causes the scraper to drop all metrics
     silently. You'll think everything is fine; your dashboards will be empty.
"""

import unittest

# Import the classes directly, not the module-level instances.
# Tests must never share state with each other or with the running server.
# Using isolated instances means each test starts from a known-zero state.
from telemetry import Counter, Summary, Registry, make_logger


class TestCounter(unittest.TestCase):

    def setUp(self):
        # Fresh counter for every test. setUp() runs before each test method.
        self.c = Counter("test_counter", "A counter for testing")

    def test_initial_value_is_zero(self):
        """A counter must start at zero. If it doesn't, every rate computation is wrong."""
        self.assertEqual(self.c.get(), 0)

    def test_inc_by_one(self):
        self.c.inc()
        self.assertEqual(self.c.get(), 1)

    def test_inc_by_amount(self):
        self.c.inc(5)
        self.assertEqual(self.c.get(), 5)

    def test_inc_multiple_times(self):
        """Counters accumulate. This is the core contract."""
        self.c.inc()
        self.c.inc()
        self.c.inc(3)
        self.assertEqual(self.c.get(), 5)

    def test_counter_is_monotonic(self):
        """
        Counters must never decrease. This test documents the contract,
        not the implementation. If someone adds a decrement method later,
        this test should fail loudly.
        """
        self.c.inc(10)
        value_before = self.c.get()
        self.c.inc(0)   # incrementing by zero should be a no-op
        self.assertGreaterEqual(self.c.get(), value_before)

    def test_reset_returns_to_zero(self):
        """
        reset() is test infrastructure only. We test that it works correctly
        so our test setUp() is reliable — not because reset() has production value.
        """
        self.c.inc(100)
        self.c.reset()
        self.assertEqual(self.c.get(), 0)

    def test_thread_safety(self):
        """
        Concurrent increments must all be counted. Without the lock in Counter,
        this test will occasionally fail — try removing the lock and running
        this test 10 times to see non-deterministic failures.
        """
        import threading

        threads = [threading.Thread(target=self.c.inc) for _ in range(100)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(self.c.get(), 100)


class TestSummary(unittest.TestCase):

    def setUp(self):
        self.s = Summary("test_summary", "A summary for testing")

    def test_initial_count_is_zero(self):
        self.assertEqual(self.s.count(), 0)

    def test_quantile_with_no_observations_returns_zero(self):
        """
        A summary with no data must return 0, not raise an exception.
        The scraper will call quantile() immediately on startup before any
        requests have arrived. An exception here crashes the /metrics endpoint.
        """
        self.assertEqual(self.s.quantile(0.5), 0.0)
        self.assertEqual(self.s.quantile(0.99), 0.0)

    def test_single_observation(self):
        """The median of a single value is that value."""
        self.s.observe(0.042)
        self.assertAlmostEqual(self.s.quantile(0.5), 0.042, places=6)

    def test_p50_is_median(self):
        """
        With observations [1, 2, 3, 4, 5], the p50 (median) is 3.
        This is the mathematical contract for quantile(0.5).
        """
        for v in [1, 2, 3, 4, 5]:
            self.s.observe(v)
        self.assertEqual(self.s.quantile(0.5), 3)

    def test_p99_is_higher_than_p50(self):
        """
        The p99 must be greater than or equal to the p50.
        If this fails, something is wrong with the sorting or indexing logic.
        This is the invariant that makes latency percentiles meaningful.
        """
        for v in [0.01, 0.01, 0.01, 0.01, 0.01,
                  0.01, 0.01, 0.01, 0.01, 0.50]:  # 10% tail latency
            self.s.observe(v)

        p50 = self.s.quantile(0.5)
        p99 = self.s.quantile(0.99)
        self.assertGreaterEqual(p99, p50)

    def test_count_increments_with_observations(self):
        for _ in range(7):
            self.s.observe(0.1)
        self.assertEqual(self.s.count(), 7)

    def test_high_and_low_latency_distribution(self):
        """
        Simulate a service with a fast path and a slow tail.
        95% of requests at ~20ms, 5% at ~300ms.
        p50 should be well under 100ms. p99 should be near 300ms.
        This mirrors the real catalog service behaviour.
        """
        for _ in range(95):
            self.s.observe(0.020)
        for _ in range(5):
            self.s.observe(0.300)

        self.assertLess(self.s.quantile(0.50), 0.100)
        self.assertGreater(self.s.quantile(0.99), 0.100)


class TestRegistry(unittest.TestCase):

    def setUp(self):
        self.reg = Registry()

    def test_render_empty_registry(self):
        """An empty registry should produce an empty string, not raise."""
        output = self.reg.render()
        self.assertEqual(output, "")

    def test_counter_renders_help_and_type(self):
        """
        Every metric block must have # HELP and # TYPE lines.
        Without these, Prometheus will reject the exposition or misinterpret
        the metric type — treating a counter as a gauge changes how rates
        are computed.
        """
        c = Counter("http_requests_total", "Total HTTP requests")
        self.reg.register(c)
        output = self.reg.render()

        self.assertIn("# HELP http_requests_total", output)
        self.assertIn("# TYPE http_requests_total counter", output)

    def test_counter_value_appears_in_output(self):
        c = Counter("http_requests_total", "Total HTTP requests")
        self.reg.register(c)
        c.inc(42)
        output = self.reg.render()
        self.assertIn("42", output)

    def test_summary_renders_quantile_lines(self):
        s = Summary("http_request_duration_seconds", "Request latency")
        self.reg.register(s)
        for v in [0.01, 0.02, 0.03]:
            s.observe(v)
        output = self.reg.render()

        self.assertIn('quantile="0.5"',  output)
        self.assertIn('quantile="0.95"', output)
        self.assertIn('quantile="0.99"', output)
        self.assertIn("_count",          output)

    def test_summary_count_line_reflects_observations(self):
        s = Summary("http_request_duration_seconds", "Request latency")
        self.reg.register(s)
        for _ in range(13):
            s.observe(0.010)
        output = self.reg.render()
        self.assertIn("_count", output)
        # The count value should appear somewhere in the output
        self.assertIn("13", output)

    def test_multiple_metrics_all_appear(self):
        """When you register N metrics, all N must appear in the output."""
        c1 = self.reg.register(Counter("requests_total", "Requests"))
        c2 = self.reg.register(Counter("errors_total",   "Errors"))
        output = self.reg.render()
        self.assertIn("requests_total", output)
        self.assertIn("errors_total",   output)

    def test_service_label_is_present(self):
        """
        Every metric line must carry the service label.
        Without it, when ShopSphere has 15 services all exposing
        http_requests_total, you cannot tell them apart.
        """
        c = self.reg.register(Counter("http_requests_total", "Requests"))
        output = self.reg.render()
        self.assertIn('service="catalog"', output)


class TestStructuredLogger(unittest.TestCase):

    def test_log_output_is_valid_json(self):
        """
        If a log line is not valid JSON, Loki cannot parse it and the log
        is either dropped or stored as an unparseable string — losing all
        queryable fields. This test ensures the logger never produces
        malformed output.
        """
        import json
        import io
        import sys

        log = make_logger("test-service")

        captured = io.StringIO()
        sys.stdout = captured
        try:
            log("info", "test message", key="value", number=42)
        finally:
            sys.stdout = sys.__stdout__

        output = captured.getvalue().strip()
        # Must not raise
        parsed = json.loads(output)

        self.assertEqual(parsed["level"],   "info")
        self.assertEqual(parsed["service"], "test-service")
        self.assertEqual(parsed["message"], "test message")
        self.assertEqual(parsed["key"],     "value")
        self.assertEqual(parsed["number"],  42)

    def test_log_contains_timestamp(self):
        """Every log line must have a timestamp. Without it, log ordering is ambiguous."""
        import json
        import io
        import sys

        log = make_logger("test-service")

        captured = io.StringIO()
        sys.stdout = captured
        try:
            log("info", "timestamp test")
        finally:
            sys.stdout = sys.__stdout__

        parsed = json.loads(captured.getvalue().strip())
        self.assertIn("timestamp", parsed)
        # Timestamp must look like an ISO 8601 string
        self.assertRegex(parsed["timestamp"], r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

    def test_extra_kwargs_appear_in_output(self):
        """
        Arbitrary kwargs must be included in the JSON output.
        This is the mechanism that lets you attach request context —
        path, status, duration_ms — to log lines.
        """
        import json
        import io
        import sys

        log = make_logger("test-service")

        captured = io.StringIO()
        sys.stdout = captured
        try:
            log("info", "request handled", path="/products", status=200, duration_ms=47.2)
        finally:
            sys.stdout = sys.__stdout__

        parsed = json.loads(captured.getvalue().strip())
        self.assertEqual(parsed["path"],        "/products")
        self.assertEqual(parsed["status"],      200)
        self.assertAlmostEqual(parsed["duration_ms"], 47.2)


if __name__ == "__main__":
    unittest.main()