import logging
import os
import unittest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core import observability


class _MemoryExporter:
    def __init__(self, signal):
        self.signal = signal
        self.records = []

    def export(self, records):
        self.records.extend(records)
        from opentelemetry.sdk.logs.export import LogRecordExportResult
        from opentelemetry.sdk.trace.export import SpanExportResult

        return LogRecordExportResult.SUCCESS if self.signal == "logs" else SpanExportResult.SUCCESS

    def shutdown(self, timeout_millis=None):
        return None

    def force_flush(self, timeout_millis=None):
        return True


class ObservabilityTests(unittest.TestCase):
    def tearDown(self):
        observability.shutdown()
        for key in (
            "ANYLIST_OTEL_ENABLED",
            "OTEL_EXPORTER_OTLP_ENDPOINT",
            "OTEL_DEPLOYMENT_ENVIRONMENT",
            "OTEL_SERVICE_NAME",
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
