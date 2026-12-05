"""The worker's metrics, sent in OpenTelemetry to the endpoint the environment names.

A run starts its metrics once (`start_metrics`), records them as it goes and exports
them once, at its end (`export_metrics`). Without an endpoint, nothing is recorded
nor sent.
"""

import contextlib
import math
import os
import sys
from dataclasses import dataclass
from importlib.metadata import version

from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.metrics import Counter, Histogram
from opentelemetry.sdk.metrics import Counter as SdkCounter
from opentelemetry.sdk.metrics import Histogram as SdkHistogram
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    MetricExporter,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.resources import Resource

ENDPOINT_VARIABLE = "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"
"""The environment variable holding the full URL metrics are sent to."""

WORKER = "dev-worker"
"""The `worker` attribute of every metric."""

EXPORT_TIMEOUT_SECONDS = 5
"""How long the export at the end of a run may wait for the endpoint."""

DELTA = {
    SdkCounter: AggregationTemporality.DELTA,
    SdkHistogram: AggregationTemporality.DELTA,
}
"""The temporality of the counter and the histogram: each process sends only its own."""


@dataclass(frozen=True)
class _Metrics:
    """The meter provider of the process and the instruments it records with."""

    provider: MeterProvider
    runs: Counter
    duration: Histogram


_current: _Metrics | None = None


def metrics_endpoint() -> str:
    """Return the URL in `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`, stripped; empty when unset or blank."""
    return os.environ.get(ENDPOINT_VARIABLE, "").strip()


def exporter_from_environment() -> MetricExporter | None:
    """Return an OTLP/HTTP exporter to the URL in `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`,
    with delta temporality and a timeout of `EXPORT_TIMEOUT_SECONDS`.

    None when the variable is unset or blank.
    """
    endpoint = metrics_endpoint()
    if not endpoint:
        return None
    return OTLPMetricExporter(
        endpoint=endpoint,
        timeout=EXPORT_TIMEOUT_SECONDS,
        preferred_temporality=dict(DELTA),
    )


def telemetry_environment(instance: str) -> dict[str, str]:
    """Return the variables a container of the instance named `instance` receives so that Claude Code exports its metrics.

    Empty when `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` is unset or blank. Otherwise every
    `OTEL_*` variable of the worker's environment, as is, then
    `CLAUDE_CODE_ENABLE_TELEMETRY` set to `1` and `OTEL_RESOURCE_ATTRIBUTES` set to the
    `worker` and `instance` attributes, replacing any inherited value.
    """
    if not metrics_endpoint():
        return {}
    environment = {
        name: value for name, value in os.environ.items() if name.startswith("OTEL_")
    }
    environment["CLAUDE_CODE_ENABLE_TELEMETRY"] = "1"
    environment["OTEL_RESOURCE_ATTRIBUTES"] = f"worker={WORKER},instance={instance}"
    return environment


def start_metrics(instance: str, exporter: MetricExporter | None = None) -> None:
    """Start the metrics of this process for the instance named `instance`, sent by
    `exporter`, or else by the one `exporter_from_environment` gives.

    Every metric carries the attributes `worker`, `instance` and `version` (the
    version of the installed worker). Without an exporter the metrics stay off:
    recording them does nothing. Metrics started before and not exported are dropped.
    When they cannot be started, they stay off and the failure is told on standard
    error only. Never raises.
    """
    global _current
    _current = None
    try:
        _current = _started_metrics(instance, exporter)
    except Exception as error:  # noqa: BLE001
        _tell(f"The metrics could not be started: {error}")


def _tell(message: str) -> None:
    """Write `message` as one line on standard error, ignoring any failure to write it."""
    with contextlib.suppress(Exception):
        sys.stderr.write(f"{message}\n")
        sys.stderr.flush()


def _started_metrics(instance: str, exporter: MetricExporter | None) -> _Metrics | None:
    """Return the metrics of the instance named `instance`, sent by `exporter` or the
    one `exporter_from_environment` gives; None without an exporter.

    Raises whatever the OpenTelemetry SDK raises on a bad configuration.
    """
    chosen = exporter if exporter is not None else exporter_from_environment()
    if chosen is None:
        return None
    reader = PeriodicExportingMetricReader(
        chosen,
        export_interval_millis=math.inf,
        export_timeout_millis=EXPORT_TIMEOUT_SECONDS * 1000,
    )
    provider = MeterProvider(
        metric_readers=[reader],
        resource=Resource.create(
            {"worker": WORKER, "instance": instance, "version": version(WORKER)}
        ),
        shutdown_on_exit=False,
    )
    meter = provider.get_meter("dev_worker")
    return _Metrics(
        provider=provider,
        runs=meter.create_counter(
            "dev_worker.runs", description="Runs journaled, by their final status."
        ),
        duration=meter.create_histogram(
            "dev_worker.run.duration",
            unit="s",
            description="The duration of each run journaled.",
        ),
    )


def record_run(status: str, seconds: float) -> None:
    """Count one run ended with `status` and record its duration, in seconds.

    A failure to record is told on standard error only. Never raises.
    """
    if _current is None:
        return
    try:
        _current.runs.add(1, {"status": status})
        _current.duration.record(seconds, {"status": status})
    except Exception as error:  # noqa: BLE001
        _tell(f"The run could not be recorded in the metrics: {error}")


def export_metrics() -> None:
    """Send the metrics recorded since `start_metrics`, waiting at most
    `EXPORT_TIMEOUT_SECONDS` for the endpoint, then turn them off.

    Does nothing when they are off. A failed export is told on standard error only.
    Never raises.
    """
    global _current
    metrics, _current = _current, None
    if metrics is None:
        return
    try:
        metrics.provider.force_flush(timeout_millis=EXPORT_TIMEOUT_SECONDS * 1000)
        metrics.provider.shutdown(timeout_millis=EXPORT_TIMEOUT_SECONDS * 1000)
    except Exception as error:  # noqa: BLE001
        _tell(f"The metrics could not be exported: {error}")
