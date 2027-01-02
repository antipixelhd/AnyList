import asyncio
import logging
import os
import unittest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core import geoip, observability
from core.otel_metrics import OperationalMetricsState, status_score


class _MemoryExporter:
    def __init__(self, signal):
        self.signal = signal
        self.records = []
        self._preferred_temporality = {}
        self._preferred_aggregation = {}

    def export(self, records, timeout_millis=None):
        if self.signal == "metrics":
            self.records.append(records)
            from opentelemetry.sdk.metrics.export import MetricExportResult

            return MetricExportResult.SUCCESS
        self.records.extend(records)
        from opentelemetry.sdk.logs.export import LogRecordExportResult
        from opentelemetry.sdk.trace.export import SpanExportResult

        return LogRecordExportResult.SUCCESS if self.signal == "logs" else SpanExportResult.SUCCESS

    def shutdown(self, timeout_millis=None, **_kwargs):
        return None

    def force_flush(self, timeout_millis=None, **_kwargs):
        return True


class ObservabilityTests(unittest.TestCase):
    def tearDown(self):
        observability.shutdown()
        for key in (
            "ANYLIST_OTEL_ENABLED",
            "OTEL_EXPORTER_OTLP_ENDPOINT",
            "OTEL_DEPLOYMENT_ENVIRONMENT",
            "OTEL_SERVICE_NAME",
            "ANYLIST_GEOIP_MMDB_PATH",
        ):
            os.environ.pop(key, None)

    def test_disabled_by_default_does_not_construct_exporters(self):
        os.environ.pop("ANYLIST_OTEL_ENABLED", None)
        os.environ.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
        called = []
        runtime = observability.configure(_exporter_factory=lambda signal, config: called.append(signal))
        self.assertFalse(runtime.enabled)
        self.assertEqual(called, [])

    def test_enabled_exports_trace_correlated_scrubbed_log(self):
        os.environ["ANYLIST_OTEL_ENABLED"] = "true"
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://collector.invalid:4318"
        os.environ["OTEL_DEPLOYMENT_ENVIRONMENT"] = "beta"
        os.environ["OTEL_SERVICE_NAME"] = "anylist-test"
        exporters = {}

        def factory(signal, config):
            exporters[signal] = _MemoryExporter(signal)
            return exporters[signal]

        runtime = observability.configure(_exporter_factory=factory)
        self.assertTrue(runtime.enabled)
        logger = logging.getLogger("observability-test")
        tracer = runtime.tracer_provider.get_tracer("test")
        with tracer.start_as_current_span("request") as span:
            metadata_token = observability._request_metadata.set(
                {"http.request.method": "GET", "url.path": "/admin/:id"}
            )
            try:
                logger.warning(
                    "request token=%s?api_key=bad",
                    "SECRET-TOKEN",
                    extra={"authorization": "Bearer SECRET", "safe_field": "kept"},
                )
            finally:
                observability._request_metadata.reset(metadata_token)
            expected_trace_id = format(span.get_span_context().trace_id, "032x")
        runtime.force_flush()
        self.assertTrue(exporters["logs"].records)
        record = exporters["logs"].records[-1]
        self.assertNotIn("SECRET", str(record.log_record.body))
        self.assertNotIn("api_key=bad", str(record.log_record.body))
        self.assertEqual(format(record.log_record.trace_id, "032x"), expected_trace_id)
        self.assertEqual(record.resource.attributes["service.name"], "anylist-test")
        self.assertEqual(record.resource.attributes["deployment.environment"], "beta")
        self.assertNotIn("authorization", record.log_record.attributes)
        self.assertEqual(record.log_record.attributes["safe_field"], "kept")
        self.assertEqual(record.log_record.attributes["http.request.method"], "GET")
        self.assertEqual(record.log_record.attributes["url.path"], "/admin/:id")

    def test_middleware_exports_privacy_safe_http_country_and_security_metrics(self):
        os.environ["ANYLIST_OTEL_ENABLED"] = "true"
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://collector.invalid:4318"
        os.environ["OTEL_DEPLOYMENT_ENVIRONMENT"] = "main"
        exporters = {}

        def factory(signal, config):
            exporters[signal] = _MemoryExporter(signal)
            return exporters[signal]

        runtime = observability.configure(_exporter_factory=factory)

        async def fake_app(scope, receive, send):
            status = 404 if scope["path"] == "/.env" else 429 if scope["path"] == "/api/auth/login" else 200
            await send({"type": "http.response.start", "status": status, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        mw = observability.ObservabilityMiddleware(fake_app, runtime)

        async def run_requests():
            async def noop_receive():
                return {"type": "http.request", "body": b""}

            async def noop_send(_msg):
                return None

            await mw(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/api/browse/movies",
                    "headers": [(b"cf-ipcountry", b"DE"), (b"x-forwarded-for", b"203.0.113.42")],
                },
                noop_receive,
                noop_send,
            )
            await mw(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/.env",
                    "headers": [(b"cf-ipcountry", b"RU"), (b"x-forwarded-for", b"198.51.100.7")],
                },
                noop_receive,
                noop_send,
            )
            await mw(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/api/auth/login",
                    "headers": [(b"x-forwarded-for", b"127.0.0.1")],
                },
                noop_receive,
                noop_send,
            )

        asyncio.run(run_requests())
        runtime.force_flush()

        exported_names = set()
        exported_text = []
        for batch in exporters["metrics"].records:
            for rm in batch.resource_metrics:
                for sm in rm.scope_metrics:
                    for metric in sm.metrics:
                        exported_names.add(metric.name)
                        for pt in metric.data.data_points:
                            exported_text.append(str(pt.attributes))

        self.assertIn("anylist_http_requests", exported_names)
        self.assertIn("anylist_http_request_duration_ms", exported_names)
        self.assertIn("anylist_http_requests_by_country", exported_names)
        self.assertIn("anylist_security_events", exported_names)
        combined = " ".join(exported_text)
        # Raw client IPs must never appear in exported metric attributes.
        self.assertNotIn("203.0.113.42", combined)
        self.assertNotIn("198.51.100.7", combined)
        self.assertIn("DE", combined)
        self.assertIn("scanner_probe", combined)
        self.assertIn("rate_limited", combined)

    def test_geoip_resolver_handles_headers_private_ips_and_invalid_values(self):
        resolver = geoip.CountryResolver(mmdb_path=None)
        self.assertEqual(
            resolver.resolve_scope({"headers": [(b"cf-ipcountry", b"de")]}),
            "DE",
        )
        self.assertEqual(
            resolver.resolve_scope({"headers": [(b"cf-ipcountry", b"XX")], "client": ("127.0.0.1", 1234)}),
            "local",
        )
        self.assertEqual(resolver.resolve_ip("10.0.0.5"), "local")
        self.assertEqual(resolver.resolve_ip("8.8.8.8"), "unknown")
        self.assertEqual(resolver.resolve_ip("not-an-ip"), "unknown")

    def test_operational_state_applies_health_snapshot(self):
        state = OperationalMetricsState()
        state._apply_health_snapshot(
            {
                "status": "degraded",
                "checks": [
                    {"name": "database", "status": "healthy", "details": {"latency_ms": 4.2}},
                    {"name": "sync_jobs", "status": "degraded", "details": {"active": 2, "stale": 0, "failed_last_24h": 1}},
                    {"name": "pipelines", "status": "healthy", "details": {"total": 5, "failed": 0, "degraded": 0}},
                    {"name": "database_maintenance", "status": "healthy", "details": {"worst_dead_ratio": 0.03}},
                ],
            }
        )
        self.assertEqual(state.health_status, status_score("degraded"))
        self.assertEqual(state.db_latency_ms, 4.2)
        self.assertEqual(state.sync_jobs, {"active": 2, "stale": 0, "failed_24h": 1})
        self.assertEqual(state.pipelines, {"total": 5, "failed": 0, "degraded": 0})
        self.assertEqual(state.db_worst_dead_ratio, 0.03)
        self.assertEqual(state.check_statuses["database"], 1.0)
        self.assertEqual(state.check_statuses["sync_jobs"], 0.5)

    def test_shutdown_is_safe_and_removes_handler(self):
        os.environ["ANYLIST_OTEL_ENABLED"] = "true"
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://collector.invalid:4318"
        runtime = observability.configure(_exporter_factory=lambda signal, config: _MemoryExporter(signal))
        self.assertIn(runtime.log_handler, logging.getLogger().handlers)
        observability.shutdown()
        self.assertNotIn(runtime.log_handler, logging.getLogger().handlers)
        observability.shutdown()


if __name__ == "__main__":
    unittest.main()
