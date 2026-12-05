from importlib.metadata import version

import pytest
from conftest import Collector, RecordingExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
from opentelemetry.sdk.metrics.export import AggregationTemporality

from dev_worker.metrics import (
    ENDPOINT_VARIABLE,
    export_metrics,
    exporter_from_environment,
    record_run,
    start_metrics,
    telemetry_environment,
)


@pytest.mark.parametrize("value", [None, "", "  "])
def test_no_endpoint_gives_no_exporter_and_no_telemetry_variable(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is not None:
        monkeypatch.setenv(ENDPOINT_VARIABLE, value)
    monkeypatch.setenv("OTEL_METRICS_EXPORTER", "otlp")
    assert exporter_from_environment() is None
    assert telemetry_environment("alpha") == {}


def test_metrics_without_an_endpoint_record_and_send_nothing() -> None:
    start_metrics("alpha")
    record_run("completed", 1.5)
    export_metrics()
    export_metrics()


def test_the_endpoint_gives_a_delta_otlp_exporter_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "http://127.0.0.1:1/opentelemetry/v1/metrics"
    monkeypatch.setenv(ENDPOINT_VARIABLE, url)
    exporter = exporter_from_environment()
    assert isinstance(exporter, OTLPMetricExporter)
    assert exporter._endpoint == url
    temporality = exporter._preferred_temporality
    assert temporality is not None
    assert temporality[Counter] == AggregationTemporality.DELTA
    assert temporality[Histogram] == AggregationTemporality.DELTA


def test_the_endpoint_hands_every_otel_variable_and_the_worker_attributes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "http://collector:4318/v1/metrics"
    monkeypatch.setenv(ENDPOINT_VARIABLE, url)
    monkeypatch.setenv("OTEL_METRICS_EXPORTER", "otlp")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "worker=other")
    monkeypatch.setenv("NOT_OTEL_TOKEN", "secret")
    environment = telemetry_environment("alpha")
    assert environment[ENDPOINT_VARIABLE] == url
    assert environment["OTEL_METRICS_EXPORTER"] == "otlp"
    assert environment["CLAUDE_CODE_ENABLE_TELEMETRY"] == "1"
    assert environment["OTEL_RESOURCE_ATTRIBUTES"] == "worker=dev-worker,instance=alpha"
    assert "NOT_OTEL_TOKEN" not in environment


def test_a_run_is_exported_once_with_worker_instance_and_version(
    exporter: RecordingExporter,
) -> None:
    start_metrics("alpha", exporter)
    record_run("completed", 12.5)
    assert exporter.batches == []
    export_metrics()
    [resource] = exporter.resources()
    assert resource["worker"] == "dev-worker"
    assert resource["instance"] == "alpha"
    assert resource["version"] == version("dev-worker")
    assert exporter.values("dev_worker.runs", "status") == {"completed": 1}
    [duration] = exporter.points("dev_worker.run.duration")
    assert duration.count == 1
    assert duration.sum == 12.5
    assert duration.attributes["status"] == "completed"


def test_metrics_after_the_export_are_not_recorded(
    exporter: RecordingExporter,
) -> None:
    start_metrics("alpha", exporter)
    export_metrics()
    record_run("completed", 1.0)
    export_metrics()
    assert exporter.points("dev_worker.runs") == []


def test_a_failed_export_is_told_on_stderr_and_never_raises(
    exporter: RecordingExporter,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def broken(self: MeterProvider, timeout_millis: float = 30_000) -> bool:
        raise RuntimeError("Endpoint gone.")

    start_metrics("alpha", exporter)
    monkeypatch.setattr(MeterProvider, "force_flush", broken)
    export_metrics()
    assert capsys.readouterr().err == (
        "The metrics could not be exported: Endpoint gone.\n"
    )


def test_a_failed_record_is_told_on_stderr_and_never_raises(
    exporter: RecordingExporter,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def broken(self: Counter, *args: object, **kwargs: object) -> None:
        raise RuntimeError("Counter gone.")

    start_metrics("alpha", exporter)
    monkeypatch.setattr(Counter, "add", broken)
    record_run("completed", 1.0)
    export_metrics()
    assert capsys.readouterr().err == (
        "The run could not be recorded in the metrics: Counter gone.\n"
    )


BROKEN_SETTINGS = [
    ("OTEL_METRICS_EXEMPLAR_FILTER", "bogus"),
    ("OTEL_PYTHON_EXPORTER_OTLP_HTTP_METRICS_CREDENTIAL_PROVIDER", "nope"),
]


@pytest.mark.parametrize(("variable", "value"), BROKEN_SETTINGS)
def test_metrics_that_cannot_start_stay_off_told_once_on_stderr_and_never_raise(
    collector: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    variable: str,
    value: str,
) -> None:
    monkeypatch.setenv(ENDPOINT_VARIABLE, collector)
    monkeypatch.setenv(variable, value)
    start_metrics("alpha")
    record_run("completed", 1.0)
    export_metrics()
    assert Collector.received == []
    assert len(capsys.readouterr().err.splitlines()) == 1


def test_the_metrics_reach_the_endpoint_in_otlp(
    collector: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENDPOINT_VARIABLE, collector)
    start_metrics("alpha")
    record_run("failed", 3.0)
    export_metrics()
    [request] = Collector.received
    [resource] = request.resource_metrics
    attributes = {a.key: a.value.string_value for a in resource.resource.attributes}
    assert attributes["worker"] == "dev-worker"
    assert attributes["instance"] == "alpha"
    metrics = {m.name: m for s in resource.scope_metrics for m in s.metrics}
    assert set(metrics) == {"dev_worker.runs", "dev_worker.run.duration"}
    delta = AggregationTemporality.DELTA.value
    assert metrics["dev_worker.runs"].sum.aggregation_temporality == delta
    assert metrics["dev_worker.run.duration"].histogram.aggregation_temporality == delta
    assert metrics["dev_worker.run.duration"].unit == "s"
