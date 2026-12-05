import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, ClassVar

import pytest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
)
from opentelemetry.sdk.metrics.export import (
    MetricExporter,
    MetricExportResult,
    MetricsData,
)

from dev_worker.metrics import DELTA, ENDPOINT_VARIABLE


class RecordingExporter(MetricExporter):
    """A metric exporter that keeps every batch it is given."""

    def __init__(self) -> None:
        super().__init__(preferred_temporality=dict(DELTA))
        self.batches: list[MetricsData] = []

    def export(
        self, metrics_data: MetricsData, timeout_millis: float = 10_000, **kwargs: Any
    ) -> MetricExportResult:
        """Keep `metrics_data`."""
        self.batches.append(metrics_data)
        return MetricExportResult.SUCCESS

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        """Do nothing."""
        return True

    def shutdown(self, timeout_millis: float = 30_000, **kwargs: Any) -> None:
        """Do nothing."""

    def points(self, name: str) -> list[Any]:
        """Return the data points of the metric `name` in every batch."""
        return [
            point
            for batch in self.batches
            for resource in batch.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if metric.name == name
            for point in metric.data.data_points
        ]

    def values(self, name: str, attribute: str) -> dict[str, int]:
        """Return the sum of the points of the metric `name`, by their `attribute`."""
        found: dict[str, int] = {}
        for point in self.points(name):
            key = str(point.attributes[attribute])
            found[key] = found.get(key, 0) + point.value
        return found

    def resources(self) -> list[dict[str, Any]]:
        """Return the resource attributes of every batch."""
        return [
            dict(resource.resource.attributes)
            for batch in self.batches
            for resource in batch.resource_metrics
        ]


@pytest.fixture
def exporter() -> RecordingExporter:
    """Return a fresh `RecordingExporter`."""
    return RecordingExporter()


@pytest.fixture(autouse=True)
def no_metrics_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the metrics off unless a test names an endpoint."""
    monkeypatch.delenv(ENDPOINT_VARIABLE, raising=False)


class Collector(BaseHTTPRequestHandler):
    """An OTLP/HTTP metrics endpoint that keeps every request it receives."""

    received: ClassVar[list[ExportMetricsServiceRequest]] = []

    def do_POST(self) -> None:
        """Keep the request and answer 200."""
        body = self.rfile.read(int(self.headers["Content-Length"]))
        request = ExportMetricsServiceRequest()
        request.ParseFromString(body)
        Collector.received.append(request)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        """Log nothing."""


@pytest.fixture
def collector() -> Iterator[str]:
    """Serve a `Collector` on a local port; return its metrics URL."""
    Collector.received = []
    server = HTTPServer(("127.0.0.1", 0), Collector)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/opentelemetry/v1/metrics"
    server.shutdown()
    server.server_close()
