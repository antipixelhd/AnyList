"""Opt-in OpenTelemetry logs and request traces for the AnyList backend.

The module deliberately does not import OpenTelemetry at module import time.
That keeps the normal development, test, and CI path a true no-op when
``ANYLIST_OTEL_ENABLED`` is not enabled.  Exporters use bounded background
queues and short timeouts so an unavailable collector cannot hold up requests.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
import re
import time
from contextvars import ContextVar
from typing import Any, Callable


_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_QUERY_SECRET_RE = re.compile(
    r"(?i)((?:[?&\s]|^)(?:api_key|token|access_token|refresh_token|password|secret|authorization)=)[^&\s\"]+"
)
_PATH_ID_RE = re.compile(r"/[0-9a-f]{8}-[0-9a-f-]{27,}|/\d{2,}", re.IGNORECASE)
_SENSITIVE_KEYS = re.compile(
    r"(?i)(authorization|cookie|set-cookie|password|passwd|token|secret|api[_-]?key|email|user[_-]?id|username)"
)
_SCANNER_PATH_RE = re.compile(
    r"(?i)(/\.env|/\.git|/wp-login|/wp-admin|/wp-content|/xmlrpc\.php|/phpmyadmin|/pma|/cgi-bin|/actuator|/vendor/phpunit|/boaform|/HNAP1|/etc/passwd|\.(?:php|asp|aspx|jsp|cgi|sql|bak|env)$)"
)
_ROUTE_GROUP_ALIASES = {
    "oidc": "auth",
    "discover": "browse",
    "title": "titles",
    "season-tracking": "tracking",
    "trakt": "sync",
    "simkl": "sync",
    "mdblist": "sync",
    "steam": "sync",
    "bingebase": "sync",
    "netflix": "sync",
    "yamtrack": "sync",
}
_KNOWN_ROUTE_GROUPS = frozenset(
    {
        "auth",
        "browse",
        "search",
        "catalogue",
        "titles",
        "movies",
        "shows",
        "games",
        "media",
        "lists",
        "history",
        "ratings",
        "tracking",
        "calendar",
        "profile",
        "users",
        "sync",
        "webhooks",
        "comments",
        "sharing",
        "export",
        "push",
        "images",
        "people",
        "studios",
        "admin",
        "health",
        "legal",
    }
)
_request_metadata: ContextVar[dict[str, Any] | None] = ContextVar("anylist_otel_request_metadata", default=None)


def _enabled(value: str | None) -> bool:
    return (value or "").strip().lower() in _TRUE_VALUES


def _environment() -> str:
    value = os.getenv("OTEL_DEPLOYMENT_ENVIRONMENT") or os.getenv("PREVIEW_SLOT")
    value = (value or os.getenv("ANYLIST_ENVIRONMENT") or "dev").strip().lower()
    return value if value in {"beta", "main", "dev"} else "dev"


def _bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def _endpoint(base: str, signal: str) -> str:
    base = base.rstrip("/")
    suffix = f"/v1/{signal}"
    return base if base.endswith(suffix) else base + suffix


def _headers() -> dict[str, str]:
    result: dict[str, str] = {}
    for pair in (os.getenv("OTEL_EXPORTER_OTLP_HEADERS") or "").split(","):
        if "=" in pair:
            key, value = pair.split("=", 1)
            key, value = key.strip(), value.strip()
            if key and value:
                result[key] = value
    return result


def _safe_path(path: str) -> str:
    path = path.split("?", 1)[0]
    segments = path.split("/")
    dynamic_parent = {"profile", "users", "contributors", "people", "title", "studios"}
    for index, segment in enumerate(segments):
        if not segment:
            continue
        if (
            _PATH_ID_RE.fullmatch("/" + segment)
            or "@" in segment
            or len(segment) > 48
            or (index and segments[index - 1].lower() in dynamic_parent)
        ):
            segments[index] = ":id"
    return "/".join(segments)[:512]


def _route_group(path: str) -> str:
    """Low-cardinality route bucket for Prometheus/OTel metrics."""
    clean = path.split("?", 1)[0].strip("/").lower()
    if not clean:
        return "/"
    parts = [p for p in clean.split("/") if p]
    if parts and parts[0] == "api":
        parts = parts[1:]
    if parts and parts[0] == "proxy":
        parts = parts[1:]
    if not parts:
        return "/"
    head = _ROUTE_GROUP_ALIASES.get(parts[0], parts[0])
    if head in _KNOWN_ROUTE_GROUPS:
        return f"/{head}"
    return "/other"


def _status_class(status_code: int) -> str:
    if 100 <= status_code < 600:
        return f"{status_code // 100}xx"
    return "other"


def _security_event_type(raw_path: str, status_code: int) -> str | None:
    if status_code in (401, 403):
        return "auth_failure"
    if status_code == 429:
        return "rate_limited"
    if status_code >= 500:
        return "server_error"
    if status_code == 404 and _SCANNER_PATH_RE.search(raw_path.split("?", 1)[0]):
        return "scanner_probe"
    return None


def _scrub_text(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return _QUERY_SECRET_RE.sub(r"\1REDACTED", value)[:4096]


class _ScrubLogFilter(logging.Filter):
    """Remove credentials and common personal identifiers before export."""

    def filter(self, record: logging.LogRecord) -> bool:
        # Exporter/HTTP client diagnostics must not feed back into the same
        # exporter when a collector is unavailable.
        if record.name.startswith(("opentelemetry", "urllib3", "requests")):
            return False
        # Materialise the message before dropping arguments.  This prevents
        # secrets passed as ``logger.info('%s', token)`` from being exported.
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        record.msg = _scrub_text(message)
        record.args = ()
        for key, value in (_request_metadata.get() or {}).items():
            record.__dict__.setdefault(key, value)
        for key in list(record.__dict__):
            if _SENSITIVE_KEYS.search(key):
                del record.__dict__[key]
        if record.exc_info:
            # Exception text can contain a provider token or a request body.
            # Keep the normal log stream intact while avoiding a second copy in
            # the OTLP record.  The message remains available above.
            record.exc_info = None
            record.exc_text = None
        return True


@dataclass(frozen=True)
class ObservabilityConfig:
    enabled: bool
    endpoint: str | None
    environment: str
    service_name: str
    queue_size: int
    batch_size: int
    schedule_delay_ms: int
    export_timeout_ms: int
    metric_export_interval_ms: int

    @classmethod
    def from_env(cls) -> "ObservabilityConfig":
        enabled = _enabled(os.getenv("ANYLIST_OTEL_ENABLED"))
        endpoint = (os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip() or None
        # An explicit enable flag without an endpoint remains a no-op.  This
        # avoids accidental localhost network calls on developer machines.
        enabled = enabled and endpoint is not None
        return cls(
            enabled=enabled,
            endpoint=endpoint,
            environment=_environment(),
            service_name=(os.getenv("OTEL_SERVICE_NAME") or "anylist-backend").strip()[:128],
            queue_size=_bounded_int("ANYLIST_OTEL_MAX_QUEUE_SIZE", 2048, 64, 8192),
            batch_size=_bounded_int("ANYLIST_OTEL_MAX_EXPORT_BATCH_SIZE", 256, 16, 512),
            schedule_delay_ms=_bounded_int("ANYLIST_OTEL_SCHEDULE_DELAY_MS", 5000, 100, 30000),
            export_timeout_ms=_bounded_int("ANYLIST_OTEL_EXPORT_TIMEOUT_MS", 3000, 250, 10000),
            metric_export_interval_ms=_bounded_int("ANYLIST_OTEL_METRIC_EXPORT_INTERVAL_MS", 30000, 1000, 120000),
        )


@dataclass
class ObservabilityRuntime:
    config: ObservabilityConfig
    tracer_provider: Any = None
    logger_provider: Any = None
    meter_provider: Any = None
    log_handler: logging.Handler | None = None
    country_resolver: Any = None
    http_requests_counter: Any = None
    http_duration_histogram: Any = None
    http_country_counter: Any = None
    http_location_counter: Any = None
    security_events_counter: Any = None

    @property
    def enabled(self) -> bool:
        return self.config.enabled and self.tracer_provider is not None

    def force_flush(self) -> None:
        if self.logger_provider is not None:
            self.logger_provider.force_flush()
        if self.tracer_provider is not None:
            self.tracer_provider.force_flush()
        if self.meter_provider is not None:
            self.meter_provider.force_flush()

    def shutdown(self) -> None:
        if self.log_handler is not None:
            logging.getLogger().removeHandler(self.log_handler)
            self.log_handler = None
        if self.logger_provider is not None:
            self.logger_provider.shutdown()
            self.logger_provider = None
        if self.tracer_provider is not None:
            self.tracer_provider.shutdown()
            self.tracer_provider = None
        if self.meter_provider is not None:
            self.meter_provider.shutdown()
            self.meter_provider = None
        if self.country_resolver is not None:
            self.country_resolver.close()
            self.country_resolver = None


_runtime: ObservabilityRuntime | None = None


def configure(*, _exporter_factory: Callable[[str, ObservabilityConfig], Any] | None = None) -> ObservabilityRuntime:
    """Configure the process once, returning a disabled runtime by default.

    ``_exporter_factory`` is intentionally private and exists for unit tests so
    they can use in-memory exporters without making network calls.
    """

    global _runtime
    config = ObservabilityConfig.from_env()
    if _runtime is not None and _runtime.config == config:
        return _runtime
    if _runtime is not None:
        _runtime.shutdown()
        _runtime = None
    runtime = ObservabilityRuntime(config)
    if not config.enabled:
        _runtime = runtime
        return runtime
    try:
        from opentelemetry import propagate
        from opentelemetry.sdk.logs import LoggerProvider
        from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.instrumentation.logging.handler import LoggingHandler
        from core.geoip import CountryResolver
        from core.otel_metrics import register_operational_gauges

        _ = propagate  # imported here to verify the API is available
        resource = Resource.create(
            {
                "service.name": config.service_name,
                "service.instance.id": f"{config.service_name}-{config.environment}",
                "deployment.environment": config.environment,
            }
        )
        if _exporter_factory is None:
            from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            log_exporter = OTLPLogExporter(
                endpoint=_endpoint(config.endpoint or "", "logs"),
                timeout=max(1, config.export_timeout_ms // 1000),
                headers=_headers(),
            )
            span_exporter = OTLPSpanExporter(
                endpoint=_endpoint(config.endpoint or "", "traces"),
                timeout=max(1, config.export_timeout_ms // 1000),
                headers=_headers(),
            )
            metric_exporter = OTLPMetricExporter(
                endpoint=_endpoint(config.endpoint or "", "metrics"),
                timeout=max(1, config.export_timeout_ms // 1000),
                headers=_headers(),
            )
        else:
            log_exporter = _exporter_factory("logs", config)
            span_exporter = _exporter_factory("traces", config)
            metric_exporter = _exporter_factory("metrics", config)
        logger_provider = LoggerProvider(resource=resource)
        logger_provider.add_log_record_processor(
            BatchLogRecordProcessor(
                log_exporter,
                max_queue_size=config.queue_size,
                max_export_batch_size=config.batch_size,
                schedule_delay_millis=config.schedule_delay_ms,
                export_timeout_millis=config.export_timeout_ms,
            )
        )
        tracer_provider = TracerProvider(resource=resource)
        tracer_provider.add_span_processor(
            BatchSpanProcessor(
                span_exporter,
                max_queue_size=config.queue_size,
                max_export_batch_size=config.batch_size,
                schedule_delay_millis=config.schedule_delay_ms,
                export_timeout_millis=config.export_timeout_ms,
            )
        )
        metric_reader = PeriodicExportingMetricReader(
            metric_exporter,
            export_interval_millis=config.metric_export_interval_ms,
            export_timeout_millis=config.export_timeout_ms,
        )
        meter_provider = MeterProvider(resource=resource, metric_readers=[metric_reader])
        meter = meter_provider.get_meter("anylist.backend")
        runtime.http_requests_counter = meter.create_counter("anylist_http_requests")
        runtime.http_duration_histogram = meter.create_histogram("anylist_http_request_duration_ms")
        runtime.http_country_counter = meter.create_counter("anylist_http_requests_by_country")
        runtime.http_location_counter = meter.create_counter("anylist_http_requests_by_location")
        runtime.security_events_counter = meter.create_counter("anylist_security_events")
        register_operational_gauges(meter)
        runtime.country_resolver = CountryResolver.from_env()

        handler = LoggingHandler(level=logging.NOTSET, logger_provider=logger_provider)
        handler.addFilter(_ScrubLogFilter())
        logging.getLogger().addHandler(handler)
        runtime.tracer_provider = tracer_provider
        runtime.logger_provider = logger_provider
        runtime.meter_provider = meter_provider
        runtime.log_handler = handler
    except Exception:
        # Optional observability must never prevent the API from booting.
        logging.getLogger(__name__).warning("OpenTelemetry setup unavailable; continuing without export")
    _runtime = runtime
    return runtime


def shutdown() -> None:
    global _runtime
    if _runtime is not None:
        _runtime.shutdown()
        _runtime = None


class ObservabilityMiddleware:
    """Create a bounded server span and record safe request metadata."""

    def __init__(self, app: Any, runtime: ObservabilityRuntime):
        self.app = app
        self.runtime = runtime
        self.tracer = runtime.tracer_provider.get_tracer("anylist.backend")

    async def __call__(self, scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        from opentelemetry import context, propagate
        from opentelemetry.trace import SpanKind, Status, StatusCode

        carrier = {
            key.decode("latin1"): value.decode("latin1")
            for key, value in scope.get("headers", [])
        }
        parent = propagate.extract(carrier)
        token = context.attach(parent)
        started = time.perf_counter()
        status_code = 500
        raw_path = scope.get("path", "/")
        method = str(scope.get("method", "GET")).upper()[:16]
        path = _safe_path(raw_path)
        route_group = _route_group(raw_path)
        geo = (
            self.runtime.country_resolver.resolve_location_scope(scope)
            if self.runtime.country_resolver is not None
            else None
        )
        country = geo.country if geo is not None else "unknown"
        metadata_token = _request_metadata.set(
            {"http.request.method": method, "url.path": path}
        )
        try:
            with self.tracer.start_as_current_span(
                f"{method} {path}", kind=SpanKind.SERVER
            ) as span:
                span.set_attribute("http.request.method", method)
                span.set_attribute("url.path", path)
                span.set_attribute("service.name", self.runtime.config.service_name)
                span.set_attribute("deployment.environment", self.runtime.config.environment)

                async def send_wrapper(message: dict[str, Any]) -> None:
                    nonlocal status_code
                    if message.get("type") == "http.response.start":
                        status_code = int(message.get("status", 500))
                        span.set_attribute("http.response.status_code", status_code)
                    await send(message)

                try:
                    await self.app(scope, receive, send_wrapper)
                except Exception as exc:
                    span.record_exception(exc)
                    span.set_status(Status(StatusCode.ERROR))
                    raise
                finally:
                    duration_ms = round((time.perf_counter() - started) * 1000, 2)
                    span.set_attribute("http.server.duration_ms", duration_ms)
                    if status_code >= 500:
                        span.set_status(Status(StatusCode.ERROR))
                    status_cls = _status_class(status_code)
                    metric_attrs = {
                        "method": method,
                        "route_group": route_group,
                        "status_class": status_cls,
                    }
                    if self.runtime.http_requests_counter is not None:
                        self.runtime.http_requests_counter.add(1, metric_attrs)
                    if self.runtime.http_duration_histogram is not None:
                        self.runtime.http_duration_histogram.record(duration_ms, metric_attrs)
                    if self.runtime.http_country_counter is not None:
                        self.runtime.http_country_counter.add(1, {"country": country})
                    if (
                        self.runtime.http_location_counter is not None
                        and geo is not None
                        and geo.location
                        and geo.lat is not None
                        and geo.lon is not None
                    ):
                        self.runtime.http_location_counter.add(
                            1,
                            {
                                "country": country,
                                "location": geo.location,
                                "lat": f"{geo.lat:.1f}",
                                "lon": f"{geo.lon:.1f}",
                            },
                        )
                    sec_event = _security_event_type(raw_path, status_code)
                    if sec_event and self.runtime.security_events_counter is not None:
                        self.runtime.security_events_counter.add(
                            1, {"event_type": sec_event, "country": country}
                        )
        finally:
            _request_metadata.reset(metadata_token)
            context.detach(token)


def install_middleware(app: Any, runtime: ObservabilityRuntime | None = None) -> None:
    runtime = runtime or configure()
    if runtime.enabled:
        app.add_middleware(ObservabilityMiddleware, runtime=runtime)

